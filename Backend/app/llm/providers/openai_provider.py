"""
OpenAI Provider - Adapter for OpenAI API and compatible endpoints

Supports:
- OpenAI GPT-4, GPT-4 Turbo, GPT-3.5 Turbo
- OpenAI-compatible APIs (DeepSeek, Azure OpenAI, local proxies)
- Custom base URLs for self-hosted endpoints

Features:
- Async API calls with httpx
- Automatic retry with exponential backoff
- Streaming support (future)
- Token usage tracking
"""

import time
from typing import Dict, Optional

import httpx

from app.core.logger import logger
from app.llm.providers.base import (
    AuthenticationError,
    BaseLLMProvider,
    ConnectionTestResult,
    LLMConfig,
    LLMResponse,
    ModelNotFoundError,
    ProviderError,
    ProviderType,
    RateLimitError,
    TransientError,
)

# =============================================================================
# OPENAI PROVIDER
# =============================================================================

class OpenAIProvider(BaseLLMProvider):
    """
    OpenAI API provider with support for compatible endpoints.
    
    Works with:
    - OpenAI API (api.openai.com)
    - Azure OpenAI
    - DeepSeek API (deepseek.com)
    - Local OpenAI-compatible servers (vLLM, text-generation-webui)
    - Any OpenAI-compatible proxy
    
    Usage:
        provider = OpenAIProvider(
            model="gpt-4",
            api_key="sk-...",
        )
        
        response = await provider.generate(
            prompt="Hello, how are you?",
            system_prompt="You are a helpful assistant.",
            config=LLMConfig(temperature=0.7)
        )
    """
    
    def __init__(
        self,
        model: str = "gpt-4",
        api_key: Optional[str] = None,
        base_url: Optional[str] = None,
        timeout: float = 120.0,
        max_retries: int = 3,
        organization: Optional[str] = None,
    ):
        """
        Initialize OpenAI provider.
        
        Args:
            model: Model ID (e.g., "gpt-4", "gpt-4-turbo")
            api_key: OpenAI API key
            base_url: Custom base URL (for compatible APIs)
            timeout: Request timeout in seconds
            max_retries: Retry attempts on failure
            organization: OpenAI organization ID (optional)
        """
        super().__init__(
            model=model,
            api_key=api_key,
            base_url=base_url,
            timeout=timeout,
            max_retries=max_retries,
        )
        self.organization = organization
        self._client: Optional[httpx.AsyncClient] = None
    
    @property
    def provider_type(self) -> ProviderType:
        return ProviderType.OPENAI
    
    @property
    def default_base_url(self) -> str:
        return "https://api.openai.com/v1"
    
    def _get_headers(self) -> Dict[str, str]:
        """Build request headers"""
        headers = {
            "Content-Type": "application/json",
            "Authorization": f"Bearer {self.api_key}",
        }
        if self.organization:
            headers["OpenAI-Organization"] = self.organization
        return headers
    
    async def _get_client(self) -> httpx.AsyncClient:
        """Get or create HTTP client"""
        return await self._get_http_client()
    
    async def generate(
        self,
        prompt: str,
        system_prompt: Optional[str] = None,
        config: Optional[LLMConfig] = None,
    ) -> LLMResponse:
        """
        Generate completion using OpenAI Chat Completions API.
        
        Implements automatic retry with exponential backoff for transient errors.
        
        Args:
            prompt: User message
            system_prompt: System instructions
            config: Generation configuration
            
        Returns:
            LLMResponse with generated content
        """
        config = config or LLMConfig()
        self._log_request(prompt, system_prompt)
        
        # Build messages
        messages = []
        if system_prompt:
            messages.append({"role": "system", "content": system_prompt})
        messages.append({"role": "user", "content": prompt})
        
        # Build request payload
        payload = {
            "model": self.model,
            "messages": messages,
            "temperature": config.temperature,
            "max_tokens": config.max_tokens,
            "top_p": config.top_p,
        }
        
        if config.presence_penalty != 0.0:
            payload["presence_penalty"] = config.presence_penalty
        if config.frequency_penalty != 0.0:
            payload["frequency_penalty"] = config.frequency_penalty
        if config.stop_sequences:
            payload["stop"] = config.stop_sequences
        
        # Retry loop with exponential backoff
        retry_count = 0
        last_error = None
        
        while retry_count <= self.max_retries:
            try:
                client = await self._get_client()
                start_time = time.time()
                
                response = await client.post(
                    "/chat/completions",
                    json=payload,
                    headers=self._get_headers(),
                )
                latency_ms = (time.time() - start_time) * 1000
                
                if response.status_code == 200:
                    data = response.json()
                    
                    # Defensive validation of response structure
                    if not isinstance(data, dict):
                        raise ProviderError(f"Invalid response format: expected dict, got {type(data).__name__}")
                    
                    choices = data.get("choices", [])
                    if not isinstance(choices, list) or len(choices) == 0:
                        raise ProviderError(f"Invalid response: missing or empty 'choices' array. Raw: {data}")
                    
                    first_choice = choices[0]
                    message = first_choice.get("message", {})
                    if not isinstance(message, dict):
                        message = {}
                    content = message.get("content") or ""  # Coerce None to empty string
                    finish_reason = first_choice.get("finish_reason")
                    
                    # Safely extract usage
                    usage_data = data.get("usage", {})
                    if not isinstance(usage_data, dict):
                        usage_data = {}
                    
                    llm_response = LLMResponse(
                        content=content,
                        model=data.get("model", self.model),
                        provider=self.provider_type.value,
                        usage={
                            "prompt_tokens": usage_data.get("prompt_tokens", 0),
                            "completion_tokens": usage_data.get("completion_tokens", 0),
                            "total_tokens": usage_data.get("total_tokens", 0),
                        },
                        finish_reason=finish_reason,
                        raw_response=data,
                    )
                    
                    self._log_response(llm_response)
                    logger.debug(f"OpenAI request completed in {latency_ms:.0f}ms")
                    
                    return llm_response
                else:
                    self._handle_error_response(response)
            
            except RateLimitError as e:
                last_error = e
                retry_count += 1
                if retry_count <= self.max_retries:
                    # Use retry_after if provided, otherwise exponential backoff
                    wait_time = e.retry_after if e.retry_after else min(2 ** retry_count * 2, 30)
                    logger.warning(f"Rate limit hit, retrying in {wait_time}s (attempt {retry_count}/{self.max_retries})")
                    import asyncio
                    await asyncio.sleep(wait_time)
                else:
                    raise
                    
            except TransientError as e:
                last_error = e
                retry_count += 1
                if retry_count <= self.max_retries:
                    wait_time = min(2 ** retry_count, 30)
                    logger.warning(f"Transient error, retrying in {wait_time}s (attempt {retry_count}/{self.max_retries}): {e}")
                    import asyncio
                    await asyncio.sleep(wait_time)
                else:
                    raise
                    
            except httpx.TimeoutException:
                last_error = TransientError(f"OpenAI request timed out after {self.timeout}s")
                retry_count += 1
                if retry_count <= self.max_retries:
                    logger.warning(f"Timeout, retrying (attempt {retry_count}/{self.max_retries})")
                    import asyncio
                    await asyncio.sleep(min(2 ** retry_count, 30))
                else:
                    raise last_error
                    
            except httpx.RequestError as e:
                last_error = TransientError(f"Network error: {e}")
                retry_count += 1
                if retry_count <= self.max_retries:
                    logger.warning(f"Network error, retrying (attempt {retry_count}/{self.max_retries})")
                    import asyncio
                    await asyncio.sleep(min(2 ** retry_count, 30))
                else:
                    raise last_error
                    
            except (AuthenticationError, ProviderError):
                # Don't retry auth or permanent errors
                raise
        
        # Should not reach here, but just in case
        if last_error:
            raise last_error
        raise ProviderError("Max retries exceeded")
    
    def _handle_error_response(self, response: httpx.Response):
        """Parse and raise appropriate exception for error responses"""
        self._raise_http_error(
            response,
            provider_label="OpenAI",
            auth_401_prefix="Invalid API key",
            not_found_label="Model not found",
        )
    
    async def test_connection(self) -> ConnectionTestResult:
        """
        Test OpenAI API connectivity.
        
        Performs a minimal Chat Completion to verify API access.
        """
        try:
            start_time = time.time()
            
            response = await self.generate(
                prompt="Say 'OK' to confirm connection.",
                system_prompt="Respond only with 'OK'.",
                config=LLMConfig(max_tokens=10, temperature=0),
            )
            
            latency_ms = (time.time() - start_time) * 1000
            
            return ConnectionTestResult(
                success=True,
                message=f"Connected to OpenAI ({self.model})",
                latency_ms=latency_ms,
                model_info={
                    "model": response.model,
                    "provider": self.provider_type.value,
                },
            )
        except AuthenticationError as e:
            return ConnectionTestResult(
                success=False,
                message=str(e),
                error_code="AUTH_ERROR",
            )
        except ModelNotFoundError as e:
            return ConnectionTestResult(
                success=False,
                message=str(e),
                error_code="MODEL_NOT_FOUND",
            )
        except Exception as e:
            return ConnectionTestResult(
                success=False,
                message=f"Connection failed: {e}",
                error_code="CONNECTION_ERROR",
            )
    
    def __del__(self):
        """Cleanup on deletion - best effort, no guarantees"""
        # Note: __del__ is unreliable for async cleanup
        # The close() method should be called explicitly when possible
        if self._client and not self._client.is_closed:
            try:
                # Synchronously close the transport layer
                self._client._transport.close()
            except Exception:
                pass  # Best effort cleanup, ignore errors
