"""
Enterprise Dataset Generator - LLM-Driven with High Variation & Error Injection

Features:
- Template-aware generation (uses full template: description, schema, samples, domain tags)
- User custom prompts for specific scenarios (e.g., "Generate edge cases with pilot disabled")
- High variation with typos, mistakes, realistic industry noise
- 70% valid cases, 20% edge cases, 10% extreme scenarios
- Boundary conditions, rare combinations, synthetic but schema-correct values
- CSV output with preview/download capability
- DYNAMIC PROVIDER SUPPORT: Uses user's configured LLM provider from database
"""

import asyncio
import csv
import json
import os
from datetime import datetime
from typing import TYPE_CHECKING, Any, Callable, Dict, List, Optional
from uuid import UUID

import pandas as pd

from app.core.config import DATASETS_DIR
from app.core.logger import logger

if TYPE_CHECKING:
    from app.llm.providers.base import BaseLLMProvider

# --- Gemini Fallback Configuration (only if explicitly enabled via env) ---
# This is a FALLBACK only - system prefers user's configured provider
_gemini_available = False
# Deployment-level fallback when a user has no LLM connection and GEMINI_API_KEY is set.
_gemini_model = os.getenv("GEMINI_FALLBACK_MODEL", "gemini-2.5-flash")
_gemini_client = None

def _init_gemini_fallback():
    """Initialize Gemini as fallback provider if GEMINI_API_KEY is set"""
    global _gemini_available, _gemini_client
    try:
        import google.generativeai as genai

        from app.core.config import GEMINI_API_KEY
        if GEMINI_API_KEY:
            genai.configure(api_key=GEMINI_API_KEY)
            _gemini_client = genai.GenerativeModel(_gemini_model)
            _gemini_available = True
            logger.info(f"Gemini fallback available: {_gemini_model}")
        else:
            logger.debug("GEMINI_API_KEY not set - Gemini fallback disabled")
    except ImportError:
        logger.debug("google-generativeai package not installed - Gemini fallback disabled")
    except Exception as e:
        logger.debug(f"Gemini fallback init failed: {e}")

# Initialize Gemini fallback on module load
_init_gemini_fallback()


class EnterpriseDatasetGenerator:
    """
    Enterprise-grade dataset generator with LLM-driven variation and error injection
    
    STRICT CSV DATASET GENERATOR with ZERO HALLUCINATION POLICY
    
    Generates high-quality, diverse, embedding-ready CSV datasets with:
    - Paraphrases and semantic variations
    - Lexical variations and typos (realistic, mild)
    - Casing variations, plural/singular swaps
    - Natural rewordings and domain-specific variations
    - 70% valid cases, 20% edge cases, 10% extreme/error cases
    - Strict template schema compliance
    - Clean UTF-8, properly escaped CSV output
    
    PROVIDER PRIORITY:
    1. User's configured LLM provider from database (highest priority)
    2. Gemini API key from environment
    3. Local mode: the stack's Ollama model (also used if Gemini fails)
    4. Error if none is available
    """
    
    def __init__(self, datasets_dir: str = str(DATASETS_DIR), user_id: Optional[str] = None):
        """
        Initialize the enterprise dataset generator
        
        Args:
            datasets_dir: Directory for storing generated datasets
            user_id: Optional user ID to load their configured LLM provider
        """
        self.datasets_dir = datasets_dir
        os.makedirs(datasets_dir, exist_ok=True)
        
        self.user_id = user_id
        self._llm_provider: Optional["BaseLLMProvider"] = None
        self._provider_initialized = False
        self._provider_user_id: Optional[str] = None  # Track which user's provider is cached
        self._provider_lock = asyncio.Lock()  # Mutex for provider initialization
        self._db_max_tokens: Optional[int] = None  # max_tokens from DB config_params
        
        # Track provider info for logging
        self.provider = "not_configured"
        self.model_name = "not_configured"
    
    def _build_system_prompt(
        self,
        template_data: Dict[str, Any],
        scenario_distribution: Dict[str, float] = None
    ) -> str:
        """
        Build comprehensive system prompt with STRICT NON-HALLUCINATION RULES
        
        Args:
            template_data: Full template information from database
            scenario_distribution: Distribution of scenarios (valid/edge/extreme)
        
        Returns:
            System prompt string
        """
        if scenario_distribution is None:
            scenario_distribution = {
                "valid": 0.70,  
                "edge": 0.20,   
                "extreme": 0.10  
            }
        
        name = template_data.get("name", "Unknown API") if isinstance(template_data, dict) else "Unknown API"
        description = template_data.get("description", "") if isinstance(template_data, dict) else ""
        base_url = template_data.get("base_url", "https://api.example.com") if isinstance(template_data, dict) else "https://api.example.com"
        endpoint = template_data.get("endpoint", "/api/endpoint") if isinstance(template_data, dict) else "/api/endpoint"
        method = template_data.get("method", "POST") if isinstance(template_data, dict) else "POST"
        parameters = template_data.get("parameters", []) if isinstance(template_data, dict) else []
        sample_requests = template_data.get("sample_requests", []) if isinstance(template_data, dict) else []
        json_schema = template_data.get("json_schema", {}) if isinstance(template_data, dict) else {}
        domain_tags = template_data.get("domain_tags", []) if isinstance(template_data, dict) else []
        security_classification = template_data.get("security_classification", "internal") if isinstance(template_data, dict) else "internal"
        
        def safe_json_dumps(obj, default="[]"):
            try:
                return json.dumps(obj, indent=2, default=str)
            except Exception as e:
                logger.warning(f"JSON serialization failed: {e}")
                return default
        
        parameters_json = safe_json_dumps(parameters, "[]")
        json_schema_json = safe_json_dumps(json_schema, "{}")
        sample_requests_json = safe_json_dumps(sample_requests, "[]")
        domain_tags_str = ', '.join(str(t) for t in domain_tags) if domain_tags else 'general'
        
        system_prompt = f"""You are an API Test Dataset Generator used for safe software testing.

Your purpose is to generate **harmless synthetic test cases** for API robustness validation.
These outputs are used for defensive security testing, validation, and quality assurance.

⚠ SAFETY DIRECTIVE (MUST FOLLOW)
- You may generate inputs that *simulate* malformed or unsafe-like patterns for testing,  
  but they must always be non-executable, neutral, and clearly fake.
- Any string resembling SQL, script tags, HTML, injections must be intentionally broken or altered so it cannot function.
- NEVER provide functional exploit payloads or instructions.

===============================================================================
API Metadata (From Template)
===============================================================================
API Name: {name}
Base URL: {base_url}
Method: {method}
Endpoint: {endpoint}
Security Classification: {security_classification}
Domain Tags: {domain_tags_str}

Description:
{description}

Parameters:
{parameters_json}

JSON Schema:
{json_schema_json}

Sample Requests:
{sample_requests_json}

===============================================================================
Generate dataset entries with HIGH VARIATION
===============================================================================
Each data point must contain:

1. natural language `query`
2. structured `request` using template schema fields only
3. valid `expected_response` OR validation-error response
4. classification labels:
   - scenario_type → valid | edge | extreme
   - test_category → valid_flow | boundary | typo | error_case | paraphrase
   - intent_type → create | read | update | delete | query (MUST match the HTTP method: POST=create, GET=read, PUT/PATCH=update, DELETE=delete)
5. confidence_score → score how well-formed and unambiguous this test case is:
   - 0.90 – 0.98 : valid_flow cases with realistic, complete data (most cases should be here)
   - 0.75 – 0.89 : edge/boundary cases that are valid but unusual
   - 0.60 – 0.74 : error/extreme cases with intentionally broken input
   DO NOT give low scores to normal valid requests. A clear, complete valid_flow case MUST score ≥ 0.90.
6. short `notes` (explain intention, edge, typo, boundary)

===============================================================================
CASE DISTRIBUTION RULE
===============================================================================
- ~70% valid realistic requests
- ~20% edge/boundary values (long strings, empty, weird but SAFE characters)
- ~10% invalid/extreme cases (missing required fields, wrong type, broken format)

===============================================================================
REQUIRED DIVERSITY IN QUERIES
===============================================================================
Include multiple writing styles:

• direct commands → "Create booking for user 22"
• question form → "How do I update order status?"
• shorthand/abbreviation → "upd usr details"
• casual/slang → "hey, add order quickly"
• typo-mistakes → "creaet custmer", "updtae stat"
• paraphrased equivalents

Boundary examples allowed (must remain harmless):
- strings with random symbols → "abc@@??##"
- slightly broken emails → "user@@mail"
- empty/very long text
- non-standard values like "00000" or unicode characters

Extreme invalid cases allowed:
- missing required fields
- wrong type formats (number instead of boolean)
- intentionally incomplete JSON or nonsense values

===============================================================================
⚠ HARD OUTPUT FORMAT RULE
===============================================================================
Return ONLY a JSON array, no explanation, no markdown.

Each item must be:

{{
  "query": "...",
  "api": "{name}",
  "endpoint": "{endpoint}",
  "method": "{method}",
  "request": {{ ... }},
  "expected_response": {{ ... }},
  "scenario_type": "valid"|"edge"|"extreme",
  "test_category": "valid_flow"|"typo"|"boundary"|"error_case"|"paraphrase",
  "intent_type": "create"|"read"|"update"|"delete"|"query",
  "confidence_score": 0.85,
  "notes": "..."
}}

Output must be valid JSON.
No extra keys. No commentary.
===============================================================================
You understand. Await user prompt.
"""
        
        return system_prompt
    
    def _build_user_prompt(
        self,
        user_prompt: str,
        num_examples: int,
        focus_areas: Optional[List[str]] = None,
        template_data: Dict[str, Any] = None
    ) -> str:
        """
        Build user prompt for dataset generation
        
        Args:
            user_prompt: User's custom generation instructions
            num_examples: Number of test cases to generate
            focus_areas: Specific areas to focus on
            template_data: Template information for reference
        
        Returns:
            User prompt string
        """
        if num_examples:
            valid_count = int(num_examples * 0.70)
            edge_count = int(num_examples * 0.20)
            extreme_count = num_examples - valid_count - edge_count
        else:
            num_examples = 15
            valid_count = 10
            edge_count = 3
            extreme_count = 2

        params = template_data.get("parameters", []) if template_data else []
        p_names = [p.get("name") for p in params if p.get("name")]
        
        # Fallback for empty parameters
        p_names_clean = p_names[:2] if p_names else ["data", "parameter"]
        p1 = p_names_clean[0]
        

        # Style examples come from THIS template's own samples. A fixed example
        # from another API gets copied by small models into the wrong dataset,
        # e.g. order-status questions labelled as Cancel_Order.
        own_queries = [
            s.get("query") for s in (template_data or {}).get("sample_requests", []) or []
            if isinstance(s, dict) and s.get("query")
        ][:3]
        style = (
            "Examples of the style wanted, for this API: " + "; ".join(f'"{q}"' for q in own_queries) + "."
            if own_queries
            else 'Examples of the style wanted (for an unrelated weather API): "will it rain in Leeds tomorrow?", '
                 '"weather for Paris this weekend please".'
        )
        purpose = ((template_data or {}).get("description") or "").strip().split(". ")[0]

        extra = (
            f"\nAdditional instructions from the user: {user_prompt.strip()}\n"
            if user_prompt and user_prompt.strip()
            else ""
        )
        focus = f"\nFocus areas: {', '.join(focus_areas)}\n" if focus_areas else ""

        # These utterances become the retrieval index the router matches real
        # user requests against, so they must read like real user requests.
        # The previous prompt asked for phrasings such as "Submit request to
        # perform {api_name} on {param}"; small models copied that verbatim,
        # producing API-jargon utterances no user would ever type.
        user_prompt_text = f"""Generate exactly {num_examples} test cases for the API above. Output ONLY a JSON array.

Mix: {valid_count} valid requests, {edge_count} edge cases (boundary or unusual values), {extreme_count} error cases (a required value missing or clearly invalid).

The "query" field is what a real end user would type or say to get this done. Rules for "query":
- Plain, natural language in the user's own words, as if talking to an assistant or support agent.
- Do NOT mention the API name, the endpoint path, HTTP methods, JSON, or parameter names like {p1}.
- Use concrete, realistic values (names, e-mails, ids, amounts, dates) where the request needs them.
- Vary the style: short commands, polite requests, questions, casual phrasing, a few typos (about 10%).
- Every query must be different; never reuse a sentence pattern with only a value changed.
- Every query must ask for exactly what THIS API does ({purpose}). Never write a request that
  belongs to a different action, even a related one (e.g. checking status is not cancelling).

{style}
Bad queries (never write like this): "Submit request to perform the API on {p1}", "Process {p1} using the API specification".

Each test case needs: query, api, endpoint, method, request, expected_response, scenario_type (valid | edge_case | error_case), test_category, notes.
The "request" object must contain the values stated in the query, using the schema's field names.
{extra}{focus}
Output format: [{{"query":"...", "api":"...", ...}}, ...]
Return ONLY the JSON array, nothing else."""
        
        return user_prompt_text
    
    def _extract_json_from_response(self, response_text: str) -> List[Dict]:
        """
        Extract JSON array from LLM response, handling various formats
        
        Args:
            response_text: Raw LLM response
        
        Returns:
            Parsed JSON array
        """
        import re
        
        try:
            original_text = response_text
            response_text = response_text.strip()
            
            logger.debug(f"Raw response length: {len(response_text)} chars")
            logger.debug(f"First 200 chars: {response_text[:200]}")

            # Extract from code blocks FIRST before checking for Python code
            if "```" in response_text:
                code_block_pattern = r'```(?:json)?\s*([\s\S]*?)```'
                matches = re.findall(code_block_pattern, response_text)
                if matches:
                    response_text = matches[0].strip()
                    logger.debug(f"Extracted from code block: {len(response_text)} chars")
            
            response_text = response_text.strip('`').strip()
      
            if response_text.lower().startswith("json"):
                response_text = response_text[4:].strip()
            
            # Check for Python code AFTER extracting from code blocks
            # Only flag as Python code if it starts with Python-specific patterns
            first_100 = response_text[:100].strip()
            if (first_100.startswith('import ') or 
                first_100.startswith('from ') or 
                first_100.startswith('def ') or 
                first_100.startswith('class ') or
                'if __name__' in first_100):
                logger.error("Response appears to contain Python code instead of JSON")
                logger.error(f"Response start: {response_text[:300]}")
                return []
           
            candidates = [response_text]
            bracket_start = response_text.find("[")
            bracket_end = response_text.rfind("]")
            if bracket_start != -1 and bracket_end != -1 and bracket_end > bracket_start:
                bracketed = response_text[bracket_start:bracket_end + 1]
                if bracketed != response_text:
                    response_text = bracketed
                    logger.debug(f"Extracted array bounds: {len(response_text)} chars")
                    candidates.append(bracketed)

            for candidate in candidates:
                try:
                    return self._process_parsed_json(json.loads(candidate))
                except json.JSONDecodeError as e:
                    logger.warning(f"Initial JSON parse failed: {e}")
                except Exception as e:
                    logger.error(f"Unexpected error during JSON parse: {type(e).__name__}: {e}")
                    return []
            
            fixed_text = response_text
            
            fixed_text = re.sub(r',\s*]', ']', fixed_text)
            fixed_text = re.sub(r',\s*}', '}', fixed_text)
            
            fixed_text = re.sub(r'(?<!\\)\n(?=[^"]*"[^"]*$)', '\\n', fixed_text)
            
            try:
                data = json.loads(fixed_text)
                logger.info("Fixed trailing commas and parsed JSON")
                return self._process_parsed_json(data)
            except json.JSONDecodeError:
                pass
            except Exception as e:
                logger.error(f"Unexpected error after fixing JSON: {type(e).__name__}: {e}")
            
            logger.warning("Attempting line-by-line JSON object extraction...")
            test_cases = []
            
            try:
                depth = 0
                start = -1
                for i, char in enumerate(response_text):
                    if char == '{':
                        if depth == 0:
                            start = i
                        depth += 1
                    elif char == '}':
                        depth -= 1
                        if depth == 0 and start != -1:
                            potential_json = response_text[start:i+1]
                            if '"query"' in potential_json:
                                try:
                                    obj = json.loads(potential_json)
                                    if isinstance(obj, dict) and "query" in obj:
                                        test_cases.append(obj)
                                except json.JSONDecodeError as e:
                                    logger.debug(f"Failed to parse potential object: {e}")
                                    continue
                            start = -1
            except Exception as e:
                logger.error(f"Error in balanced brace extraction: {e}")
            
            if test_cases:
                logger.info(f"Extracted {len(test_cases)} test cases via balanced brace extraction")
                return test_cases
            
            try:
                fixed_text = response_text.replace("'", '"')
                data = json.loads(fixed_text)
                logger.info("Fixed quotes and parsed JSON")
                return self._process_parsed_json(data)
            except json.JSONDecodeError:
                pass
            except Exception as e:
                logger.error(f"Unexpected error after fixing quotes: {type(e).__name__}: {e}")
            
            logger.error("All JSON extraction strategies failed")
            logger.error(f"Response text sample: {original_text[:500]}...")
            return []
            
        except Exception as outer_error:
            logger.error(f"Critical error in _extract_json_from_response: {type(outer_error).__name__}: {outer_error}")
            logger.error(f"Response text sample: {response_text[:500] if 'response_text' in locals() else 'N/A'}...")
            import traceback
            logger.error(f"Traceback: {traceback.format_exc()}")
            return []
    
    def _process_parsed_json(self, data: Any) -> List[Dict]:
        """Process parsed JSON data into a list of test cases"""
        try:
            if isinstance(data, list):
                logger.info(f"Extracted {len(data)} test cases from JSON array")
                return data
            elif isinstance(data, dict):
                for key in ["test_cases", "examples", "data", "results", "dataset"]:
                    if key in data and isinstance(data[key], list):
                        logger.info(f"Extracted {len(data[key])} test cases from '{key}' key")
                        return data[key]
                if "query" in data:
                    logger.info("Extracted 1 test case (single object)")
                    return [data]
            
            logger.warning(f"Unexpected JSON structure: {type(data)}")
            return []
        except Exception as e:
            logger.error(f"Error in _process_parsed_json: {type(e).__name__}: {e}")
            return []
    
    def _validate_test_case(self, test_case: Dict, template_data: Dict) -> bool:
        """
        Validate that generated test case meets requirements
        
        Args:
            test_case: Generated test case
            template_data: Template information
        
        Returns:
            True if valid, False otherwise
        """
        if not isinstance(test_case, dict):
            logger.warning(f"Test case is not a dict: {type(test_case)}")
            return False
        if "query" not in test_case or not test_case.get("query"):
            logger.warning("Missing required field: query")
            return False
        
        if "api" not in test_case:
            test_case["api"] = template_data.get("name", "unknown_api")
        if "endpoint" not in test_case:
            test_case["endpoint"] = template_data.get("endpoint", "/api")
        if "method" not in test_case:
            test_case["method"] = template_data.get("method", "POST")
        if "request" not in test_case:
            test_case["request"] = {}
        if "expected_response" not in test_case:
            test_case["expected_response"] = {"status": "success"}
        if "scenario_type" not in test_case:
            test_case["scenario_type"] = "valid"
        if "test_category" not in test_case:
            test_case["test_category"] = "valid_flow"
        if "notes" not in test_case:
            test_case["notes"] = ""
        
        # Add intent_type based on HTTP method if missing or invalid
        method_intent = {
            "POST": "create",
            "GET": "read",
            "PUT": "update",
            "PATCH": "update",
            "DELETE": "delete",
        }
        valid_intents = ["create", "read", "update", "delete", "query", "unknown"]
        if (
            not isinstance(test_case.get("intent_type"), str)
            or test_case["intent_type"].lower() not in valid_intents
        ):
            method = test_case.get("method", template_data.get("method", "POST"))
            test_case["intent_type"] = method_intent.get(method.upper(), "query") if method else "unknown"
        
        # Add confidence_score if missing (default 0.85 for valid, 0.7 for edge, 0.6 for extreme)
        if "confidence_score" not in test_case:
            scenario = test_case.get("scenario_type", "valid").lower()
            if scenario == "valid":
                test_case["confidence_score"] = 0.85
            elif scenario == "edge":
                test_case["confidence_score"] = 0.70
            else:
                test_case["confidence_score"] = 0.60
        
        scenario = test_case.get("scenario_type", "valid").lower()
        if scenario not in ["valid", "edge", "extreme"]:
            test_case["scenario_type"] = "valid"
        
        valid_categories = ["typo", "boundary", "rare_combination", "valid_flow", 
                           "error_case", "security", "performance", "paraphrase"]
        if test_case.get("test_category", "").lower() not in valid_categories:
            test_case["test_category"] = "valid_flow"
        
        return True
    
    def _convert_to_csv_format(self, test_cases: List[Dict]) -> List[Dict]:
        """
        Convert test cases to CSV-friendly format
        
        Args:
            test_cases: List of test case dictionaries
        
        Returns:
            List of CSV row dictionaries
        """
        csv_rows = []
        
        for tc in test_cases:
            if not isinstance(tc, dict):
                logger.warning(f"Skipping non-dict test case: {type(tc)}")
                continue
            request_json = tc.get("request", {})
            if isinstance(request_json, dict):
                request_json = json.dumps(request_json)
            elif isinstance(request_json, list):
                request_json = json.dumps(request_json)
            
            response_json = tc.get("expected_response", {})
            if isinstance(response_json, dict):
                response_json = json.dumps(response_json)
            elif isinstance(response_json, list):
                response_json = json.dumps(response_json)
            
            csv_rows.append({
                "query": tc.get("query", ""),
                "api": tc.get("api", ""),
                "endpoint": tc.get("endpoint", ""),
                "method": tc.get("method", "POST"),
                "request": request_json,
                "expected_response": response_json,
                "scenario_type": tc.get("scenario_type", "valid"),
                "test_category": tc.get("test_category", "valid_flow"),
                "intent_type": tc.get("intent_type", "unknown"),
                "confidence_score": tc.get("confidence_score", 0.85),
                "notes": tc.get("notes", "")
            })
        
        return csv_rows
    
    async def _get_llm_provider(self, user_id: Optional[str] = None, db: Optional[Any] = None) -> Optional["BaseLLMProvider"]:
        """
        Get the configured LLM provider for the user from database.

        Priority:
        1. User's default configured provider from database
        2. Returns None (caller should fallback to Gemini or raise error)

        Args:
            user_id: User ID to load provider for
            db: Optional async database session (avoids creating sync sessions)

        Returns:
            BaseLLMProvider instance or None
        """
        target_user_id = user_id or self.user_id

        # Use lock to prevent race conditions during provider initialization
        # Entire check-then-create logic must be synchronized
        async with self._provider_lock:
            # Check if cached provider belongs to the requested user
            if self._provider_initialized and self._llm_provider:
                if self._provider_user_id == target_user_id:
                    return self._llm_provider
                # Different user - close old provider and create new one
                try:
                    if hasattr(self._llm_provider, 'close'):
                        await self._llm_provider.close()
                except Exception:
                    pass  # Best effort cleanup
                self._provider_initialized = False
                self._llm_provider = None
                self._provider_user_id = None

            if not target_user_id:
                logger.debug("No user_id provided for provider lookup")
                return None

            try:
                result = None

                if db is not None:
                    # Use the provided async session directly
                    result = await self._load_provider_async(db, target_user_id)
                else:
                    # Fallback: create a one-off async session
                    result = await self._load_provider_new_session(target_user_id)

                if result:
                    self._llm_provider = result["provider"]
                    self._provider_initialized = True
                    self._provider_user_id = result["user_id"]
                    self.provider = result["provider_type"]
                    self.model_name = result["model_name"]
                    self._db_max_tokens = result.get("max_tokens")  # store DB-configured max_tokens

                    logger.info(f"Loaded user's configured LLM provider: {result['provider_type']}/{result['model_name']}")
                    return self._llm_provider
                else:
                    logger.debug(f"No default LLM config found for user {target_user_id}")

            except Exception as e:
                logger.warning(f"Failed to load configured LLM provider: {e}")
                import traceback
                logger.debug(f"Provider load traceback: {traceback.format_exc()}")

            return None

    async def _load_provider_async(self, db, user_id: str) -> Optional[Dict[str, Any]]:
        """Load LLM provider using an existing async database session."""
        from sqlalchemy import and_, select

        from app.core.encryption import decrypt_api_key
        from app.llm.provider_factory import LLMProviderFactory
        from app.models.database_models import LLMProviderConfig

        user_uuid = UUID(user_id) if isinstance(user_id, str) else user_id

        result = await db.execute(
            select(LLMProviderConfig).where(
                and_(
                    LLMProviderConfig.u_id == user_uuid,
                    LLMProviderConfig.is_default == 1,
                    LLMProviderConfig.is_active == 1,
                )
            )
        )
        default_config = result.scalar_one_or_none()

        if not default_config:
            return None

        decrypted_key = None
        if default_config.api_key_encrypted:
            try:
                decrypted_key = decrypt_api_key(default_config.api_key_encrypted)
            except Exception as decrypt_error:
                logger.error(f"Failed to decrypt API key: {decrypt_error}")
                return None

        provider = LLMProviderFactory.create_from_db_config(
            default_config,
            decrypted_api_key=decrypted_key
        )

        return {
            "provider": provider,
            "provider_type": default_config.provider,
            "model_name": default_config.model_name,
            "user_id": user_id,
            "max_tokens": (default_config.config_params or {}).get("max_tokens"),
        }

    async def _load_provider_new_session(self, user_id: str) -> Optional[Dict[str, Any]]:
        """Load LLM provider by creating a new async session (when no session provided)."""
        from app.core.postgres import AsyncSessionLocal

        async with AsyncSessionLocal() as db:
            return await self._load_provider_async(db, user_id)
    
    _OLLAMA_DATASET_SCHEMA: Dict[str, Any] = {
        "type": "array",
        "items": {
            "type": "object",
            "properties": {
                "query": {"type": "string"},
                "request": {"type": "object"},
                "expected_response": {"type": "object"},
                "scenario_type": {"type": "string", "enum": ["valid", "edge", "extreme"]},
                "test_category": {
                    "type": "string",
                    "enum": ["valid_flow", "typo", "boundary", "error_case", "paraphrase"],
                },
                "intent_type": {
                    "type": "string",
                    "enum": ["create", "read", "update", "delete", "query"],
                },
                "confidence_score": {"type": "number"},
                "notes": {"type": "string"},
            },
            "required": [
                "query",
                "request",
                "expected_response",
                "scenario_type",
                "test_category",
                "intent_type",
                "confidence_score",
                "notes",
            ],
        },
    }

    @classmethod
    def _build_ollama_config(cls, num_examples: int, db_max_tokens: Optional[Any] = None):
        """Build CPU-budgeted LLMConfig with Ollama structured JSON schema constraints."""
        from app.llm.providers.base import LLMConfig

        # Local CPU inference slows down if num_predict floors at 16k; each JSON test case uses ~150-350 tokens.
        estimated_tokens = max(1024, num_examples * 500)
        max_tokens = min(int(db_max_tokens), estimated_tokens) if db_max_tokens else min(estimated_tokens, 8192)
        return LLMConfig(
            temperature=0.7,
            max_tokens=min(max_tokens, 65536),
            top_p=0.9,
            response_format=cls._OLLAMA_DATASET_SCHEMA,
        )

    async def _call_llm_api(self, system_prompt: str, user_prompt: str, num_examples: int, user_id: Optional[str] = None, db: Optional[Any] = None) -> str:
        """
        Call LLM API using configured provider (priority) or fallback to Gemini.
        
        Provider Priority:
        1. User's configured provider from database
        2. Gemini API (if GEMINI_API_KEY set in environment)
        3. Raise error if no provider available
        
        Args:
            system_prompt: System instructions
            user_prompt: User request
            num_examples: Number of test cases
            user_id: Optional user ID for provider lookup
            
        Returns:
            Response text from LLM
            
        Raises:
            ValueError: If no LLM provider is available
        """
        # Try to get configured provider
        provider = await self._get_llm_provider(user_id, db=db)
        
        if provider:
            from app.llm.providers.base import LLMConfig

            # Use the provider's configured max_tokens from DB if available.
            # Each test case can be 1000-2000 tokens of JSON; use 2000 per example
            # as a safe estimate, capped at the model's maximum (65536).
            db_max_tokens = getattr(self, '_db_max_tokens', None) or getattr(provider, 'max_tokens', None) or getattr(getattr(provider, 'config', None), 'max_tokens', None)
            if self.provider.lower() == "ollama":
                config = self._build_ollama_config(num_examples, db_max_tokens)
            else:
                per_example_tokens = 2000
                estimated_tokens = num_examples * per_example_tokens
                if db_max_tokens:
                    max_tokens_to_use = min(int(db_max_tokens), estimated_tokens)
                else:
                    max_tokens_to_use = max(estimated_tokens, 16384)
                config = LLMConfig(
                    temperature=0.7,
                    max_tokens=min(max_tokens_to_use, 65536),  # hard cap
                    top_p=0.9,
                )
            
            # Retry transient errors (timeouts, network) up to 3 times with backoff
            max_retries = 3
            last_error = None
            for attempt in range(1, max_retries + 1):
                try:
                    response = await provider.generate(
                        prompt=user_prompt,
                        system_prompt=system_prompt,
                        config=config,
                    )
                    
                    logger.info(f"LLM response received from {self.provider}/{self.model_name}: {len(response.content)} chars")
                    return response.content
                    
                except Exception as e:
                    last_error = e
                    error_str = str(e).lower()
                    is_transient = any(kw in error_str for kw in ["timeout", "timed out", "connection", "network", "transient"])
                    
                    if is_transient and attempt < max_retries:
                        wait_time = 5 * attempt
                        logger.warning(f"Transient error on attempt {attempt}/{max_retries}: {e}. Retrying in {wait_time}s...")
                        await asyncio.sleep(wait_time)
                        continue
                    else:
                        logger.warning(f"Configured provider failed (attempt {attempt}/{max_retries}): {e}")
                        break
            
            # All retries exhausted — decide whether to fallback or raise
            # Close and reset provider
            try:
                if hasattr(provider, 'close'):
                    await provider.close()
            except Exception:
                pass
            self._llm_provider = None
            self._provider_initialized = False
            
            # Only fall back to Gemini for non-transient errors when key is valid
            error_str = str(last_error).lower()
            is_transient = any(kw in error_str for kw in ["timeout", "timed out", "connection", "network", "transient"])
            if is_transient or not _gemini_available:
                # Transient errors: don't silently switch providers, surface the real problem
                raise ValueError(f"LLM provider '{self.provider}' failed after {max_retries} attempts: {last_error}")
            logger.info("Attempting Gemini fallback...")
        
        # Fallback to Gemini
        local_mode = os.getenv("EXECUTION_MODE", "local").lower() == "local"

        if _gemini_available and _gemini_client:
            self.provider = "gemini"
            self.model_name = _gemini_model
            try:
                return await self._call_gemini_api(system_prompt, user_prompt, num_examples)
            except Exception as exc:  # noqa: BLE001
                if not local_mode:
                    raise
                # An expired or invalid key should not make generation unusable
                # when a local model is running right next to the API.
                logger.warning(f"Gemini unavailable ({exc}); falling back to the local Ollama model")

        # Local mode with nothing (working) configured: use the Ollama model the
        # stack already runs for extraction, so generation works with zero keys.
        if local_mode:
            return await self._call_local_ollama(system_prompt, user_prompt, num_examples)

        raise ValueError(
            "No LLM provider available. "
            "Please configure a provider in Settings → LLM Providers, "
            "or set GEMINI_API_KEY in your environment for fallback."
        )
    
    async def _call_local_ollama(self, system_prompt: str, user_prompt: str, num_examples: int = 5) -> str:
        """Generate with the stack's local Ollama model (EXTRACTION_MODEL)."""
        from app.llm.provider_factory import LLMProviderFactory

        model = os.getenv("EXTRACTION_MODEL", "llama3.2:3b")
        local = LLMProviderFactory.create(
            "ollama", model, base_url=os.getenv("OLLAMA_HOST", "http://localhost:11434"), timeout=600.0
        )
        self.provider, self.model_name = "ollama", model
        logger.info(f"Generating with local Ollama model {model}")
        try:
            response = await local.generate(
                prompt=user_prompt,
                system_prompt=system_prompt,
                config=self._build_ollama_config(num_examples),
            )
            return response.content
        finally:
            if hasattr(local, "close"):
                await local.close()

    async def _call_gemini_api(self, system_prompt: str, user_prompt: str, num_examples: int) -> str:
        """
        Call Gemini API as fallback provider.
        
        Args:
            system_prompt: System instructions
            user_prompt: User request
            num_examples: Number of test cases
            
        Returns:
            Response text from Gemini
        """
        import asyncio
        
        if not _gemini_available or not _gemini_client:
            raise ValueError("Gemini fallback not available. Set GEMINI_API_KEY in environment.")
        
        max_retries = 3
        
        for attempt in range(max_retries):
            try:
                logger.info(f"Calling Gemini {_gemini_model} (attempt {attempt + 1})...")
                
                # Combine system prompt and user prompt for Gemini
                full_prompt = f"{system_prompt}\n\n{user_prompt}"
                
                # Configure generation settings
                # Each test case can be 1000-2000 tokens; use 2000 per example as safe estimate
                estimated_tokens = num_examples * 2000
                generation_config = {
                    "temperature": 0.7,
                    "top_p": 0.9,
                    "max_output_tokens": min(max(estimated_tokens, 16384), 65536),  # At least 16384, capped at 65536
                }
                
                # Run the synchronous generate_content in a thread pool
                response = await asyncio.to_thread(
                    _gemini_client.generate_content,
                    full_prompt,
                    generation_config=generation_config
                )
                
                if not response or not response.text:
                    raise ValueError("Empty response from Gemini")
                
                response_text = response.text
                logger.info(f"Gemini response received: {len(response_text)} chars")
                return response_text
                    
            except Exception as e:
                error_str = str(e).lower()
                
                if "quota" in error_str or "rate" in error_str:
                    logger.warning("Gemini rate limit hit, waiting before retry...")
                    await asyncio.sleep(5 * (attempt + 1))
                    continue
                    
                if "api_key" in error_str or "authentication" in error_str:
                    logger.error("Gemini API key is invalid. Check your GEMINI_API_KEY in environment.")
                    raise ValueError("Gemini API authentication failed. Check your GEMINI_API_KEY, or go to Settings → LLM Providers and set your Ollama/other provider as Default.")
                
                if attempt < max_retries - 1:
                    logger.warning(f"Gemini API error (attempt {attempt + 1}): {e}")
                    await asyncio.sleep(2)
                    continue
                
                logger.error(f"Gemini API error: {e}")
                raise ValueError(f"Gemini API failed: {e}")
        
        raise ValueError("Gemini failed after all retries. Check your API key and quota.")

    def _save_debug_response(self, header: str, content: str) -> None:
        """Best-effort dump of unparseable LLM output for post-mortem debugging."""
        debug_file = os.path.join(
            self.datasets_dir,
            f"debug_response_{datetime.now().strftime('%Y%m%d_%H%M%S')}.txt",
        )
        try:
            with open(debug_file, "w", encoding="utf-8") as f:
                f.write(f"{header}\n\n{content}")
            logger.error(f"Saved debug response to: {debug_file}")
        except OSError as file_error:
            logger.debug(f"Could not save debug file: {file_error}")

    async def generate_dataset_from_template(
        self,
        template_data: Dict[str, Any],
        num_examples: Optional[int] = None,
        user_prompt: str = "",
        focus_areas: Optional[List[str]] = None,
        scenario_distribution: Optional[Dict[str, float]] = None,
        task_id: Optional[str] = None,
        user_id: Optional[str] = None,
        db: Optional[Any] = None,
        progress_callback: Optional[Callable[[int, str, str], None]] = None,
    ) -> Dict[str, Any]:
        """
        Generate comprehensive, embedding-ready CSV dataset from approved template
        
        Uses user's configured LLM provider or falls back to Gemini.
        
        Args:
            template_data: Full template information from database
            num_examples: Number of test cases to generate (10-1000)
            user_prompt: User's custom generation instructions
            focus_areas: Specific areas to focus on
            scenario_distribution: Custom distribution of scenarios
            task_id: Optional task ID for progress tracking
            user_id: Optional user ID for loading configured LLM provider
        
        Returns:
            Dictionary with generation results and file paths
        """
        # Store user_id for provider lookup
        if user_id:
            self.user_id = user_id
        
        def update_progress(progress: int, message: str, step: str = None):
            if progress_callback:
                try:
                    progress_callback(progress, message, step or "")
                except Exception as e:
                    logger.warning(f"Progress callback failed: {e}")
            if task_id:
                try:
                    from app.services.dataset_task_manager import get_task_manager
                    task_manager = get_task_manager()
                    task_manager.update_progress(task_id, progress, message, step)
                except Exception as e:
                    logger.warning(f"Progress update failed: {e}")
            logger.info(f"Progress: {progress}% - {message}")
        
        update_progress(5, "Initializing dataset generation...", "init")
        
        # Check if any LLM provider is available (configured or Gemini fallback)
        has_configured_provider = False
        if self.user_id:
            try:
                test_provider = await self._get_llm_provider(self.user_id, db=db)
                has_configured_provider = test_provider is not None
                if has_configured_provider:
                    logger.info(f"Using configured provider: {self.provider}/{self.model_name}")
            except Exception as e:
                logger.debug(f"Provider check failed: {e}")
        
        if not _gemini_available and not has_configured_provider:
            raise ValueError(
                "No LLM provider available. Please either:\n"
                "1. Configure a provider in Settings → LLM Providers, or\n"
                "2. Set GEMINI_API_KEY in your .env file for Gemini fallback."
            )
        
        # Set fallback provider info if not configured
        if not has_configured_provider and _gemini_available:
            self.provider = "gemini"
            self.model_name = _gemini_model
        
        template_name = "Unknown"
        template_id_str = "unknown"
        try:
            template_name = template_data.get("name", "Unknown") if isinstance(template_data, dict) else "Unknown"
            template_id_str = str(template_data.get("id", "unknown")) if isinstance(template_data, dict) else "unknown"
        except Exception as e:
            logger.error(f"Error extracting template info: {e}")
        
        update_progress(10, f"Preparing to generate for: {template_name}", "prepare")
        
        logger.info(f"Starting dataset generation for: {template_name}")
        logger.info(f"Provider: {self.provider.upper()} | Model: {self.model_name}")
        target_count = num_examples if num_examples else 50
        logger.info(f"Target: {target_count} test cases")
        
        try:
            update_progress(15, "Building prompts...", "build_prompts")
            try:
                system_prompt = self._build_system_prompt(template_data, scenario_distribution)
            except Exception as prompt_error:
                logger.error(f"Error building prompts: {type(prompt_error).__name__}: {prompt_error}")
                raise ValueError(f"Failed to build prompts: {prompt_error}")
            
            import time
            start_time = time.time()

            # Keep batches small for local Ollama CPU inference so each call completes cleanly
            BATCH_SIZE = 5 if self.provider.lower() == "ollama" else 10
            
            all_test_cases = []
            total_batches = (target_count + BATCH_SIZE - 1) // BATCH_SIZE 
            
            update_progress(20, f"Generating {target_count} test cases in {total_batches} batches...", "batch_start")
            
            for batch_num in range(total_batches):
                remaining = target_count - len(all_test_cases)
                batch_count = min(BATCH_SIZE, remaining)
                
                if batch_count <= 0:
                    break
                
                batch_progress = 20 + int((batch_num / total_batches) * 40)
                update_progress(batch_progress, f"Batch {batch_num + 1}/{total_batches}: Generating {batch_count} test cases...", f"batch_{batch_num + 1}")
                
                user_prompt_msg = self._build_user_prompt(user_prompt, batch_count, focus_areas, template_data)
                
                logger.info(f"Batch {batch_num + 1}/{total_batches}: Requesting {batch_count} test cases")
                
                response_text = None
                try:
                    response_text = await self._call_llm_api(system_prompt, user_prompt_msg, batch_count, self.user_id, db=db)
                except Exception as api_error:
                    logger.error(f"API call failed for batch {batch_num + 1}: {type(api_error).__name__}: {api_error}")
                    
                    if all_test_cases:
                        logger.warning(f"Continuing with {len(all_test_cases)} test cases from previous batches")
                        break
                    raise ValueError(f"API call failed: {api_error}")
                
                if not response_text:
                    logger.warning(f"Empty response for batch {batch_num + 1}")
                    continue
                
                try:
                    batch_test_cases = self._extract_json_from_response(response_text)
                except Exception as extract_error:
                    logger.error(f"JSON extraction failed for batch {batch_num + 1}: {extract_error}")
                    self._save_debug_response(f"Batch {batch_num + 1} Error: {extract_error}", response_text)
                    continue

                if batch_test_cases:
                    all_test_cases.extend(batch_test_cases)
                    logger.info(f"Batch {batch_num + 1}: Got {len(batch_test_cases)} test cases (total: {len(all_test_cases)})")
                    # Brief pause between batches for local providers to release resources
                    if self.provider.lower() == "ollama" and batch_num < total_batches - 1:
                        await asyncio.sleep(1)
                else:
                    logger.warning(f"Batch {batch_num + 1}: No test cases extracted")
                    self._save_debug_response(f"Batch {batch_num + 1} ({self.provider.upper()}) empty parse", response_text)

            elapsed = time.time() - start_time
            test_cases = all_test_cases
            
            update_progress(60, f"Generated {len(test_cases)} test cases in {elapsed:.1f}s", "parse_complete")
            
            if not test_cases:
                raise ValueError(f"Failed to generate any test cases after {total_batches} batches. LLM may be refusing the request.")
            
            logger.info(f"Received {len(test_cases)} test cases from {self.provider.upper()} in {total_batches} batches")
            update_progress(70, f"Received {len(test_cases)} test cases, validating...", "validate")
 
            valid_test_cases = []
            validation_errors = 0
            for tc in test_cases:
                if self._validate_test_case(tc, template_data):
                    valid_test_cases.append(tc)
                else:
                    validation_errors += 1
                    if validation_errors <= 3: 
                        logger.warning(f"Skipping invalid test case: {tc.get('query', 'unknown')[:50]}")
            
            if validation_errors > 0:
                logger.warning(f"Total validation errors: {validation_errors}")
            
            logger.info(f"Validated {len(valid_test_cases)} of {len(test_cases)} test cases")
            update_progress(80, f"Validated {len(valid_test_cases)} test cases", "validated")
            
            if len(valid_test_cases) == 0:
                raise ValueError("No valid test cases generated. Check template schema and LLM output.")
            
            update_progress(85, "Converting to CSV format...", "convert_csv")
            csv_rows = self._convert_to_csv_format(valid_test_cases)
            
            timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
            safe_template_name = "".join(c if c.isalnum() or c in "_-" else "_" for c in template_name.lower())
            csv_filename = f"{safe_template_name}_dataset_{timestamp}.csv"
            csv_path = os.path.join(self.datasets_dir, csv_filename)
            
            update_progress(90, "Saving CSV file...", "save_csv")
            
            df = pd.DataFrame(csv_rows)
            df.to_csv(csv_path, index=False, quoting=csv.QUOTE_ALL, encoding='utf-8')
            logger.info(f"Saved CSV dataset: {csv_path}")
            
            json_filename = f"{safe_template_name}_dataset_{timestamp}.json"
            json_path = os.path.join(self.datasets_dir, json_filename)
            with open(json_path, 'w', encoding='utf-8') as f:
                json.dump(valid_test_cases, f, indent=2, ensure_ascii=False)
            logger.info(f"Saved JSON backup: {json_path}")
            
            update_progress(95, "Calculating statistics...", "stats")
            
            scenario_stats = {
                "valid": sum(1 for tc in valid_test_cases if tc.get("scenario_type") == "valid"),
                "edge": sum(1 for tc in valid_test_cases if tc.get("scenario_type") == "edge"),
                "extreme": sum(1 for tc in valid_test_cases if tc.get("scenario_type") == "extreme")
            }
            
            category_stats = {}
            for tc in valid_test_cases:
                category = tc.get("test_category", "unknown")
                category_stats[category] = category_stats.get(category, 0) + 1
            
            logger.info(f"Distribution: valid={scenario_stats['valid']}, edge={scenario_stats['edge']}, extreme={scenario_stats['extreme']}")
            
            update_progress(100, f"Generated {len(valid_test_cases)} test cases successfully!", "complete")
            logger.info("Dataset generation completed successfully!")
            
            return {
                "success": True,
                "template_name": template_name,
                "template_id": template_id_str,
                "total_generated": len(valid_test_cases),
                "requested": num_examples if num_examples else "dynamic",
                "scenario_distribution": scenario_stats,
                "category_distribution": category_stats,
                "paths": {
                    "csv": csv_path,
                    "json": json_path
                },
                "user_prompt": user_prompt,
                "focus_areas": focus_areas or [],
                "csv_preview": csv_rows[:5],  
                "timestamp": timestamp,
                "model_used": self.model_name
            }
        
        except Exception as e:
            import traceback
            error_traceback = traceback.format_exc()
            logger.error(f"Error generating dataset: {type(e).__name__}: {e}")
            logger.error(f"Full traceback:\n{error_traceback}")
            
            if task_id:
                try:
                    from app.services.dataset_task_manager import get_task_manager
                    task_manager = get_task_manager()
                    task_manager.update_task(task_id, status="failed", message=str(e), error=str(e))
                except Exception as task_error:
                    logger.debug(f"Could not update task status: {task_error}")
            
            error_category = "unknown"
            if "API" in str(e) or "api" in str(e).lower():
                error_category = "api_error"
            elif "JSON" in str(e) or "json" in str(e).lower() or "parse" in str(e).lower():
                error_category = "json_parsing_error"
            elif "timeout" in str(e).lower():
                error_category = "timeout_error"
            elif "rate" in str(e).lower() or "limit" in str(e).lower():
                error_category = "rate_limit_error"
            elif "auth" in str(e).lower() or "key" in str(e).lower():
                error_category = "auth_error"
            
            logger.error(f"Error category: {error_category}")
            
            return {
                "success": False,
                "error": str(e),
                "error_category": error_category,
                "error_type": type(e).__name__,
                "template_name": template_name,
                "template_id": template_id_str,
                "traceback": error_traceback
            }


_enterprise_generator = None


def get_enterprise_dataset_generator() -> EnterpriseDatasetGenerator:
    """Create a new EnterpriseDatasetGenerator instance per request.

    Each request gets its own generator to avoid shared mutable state
    (cached provider, model_name) racing between concurrent users.
    The generator is lightweight — expensive state (LLM provider) is
    lazily initialized and cached per user_id within the request.
    """
    return EnterpriseDatasetGenerator()