"""
Template Builder API - Enterprise-Grade Template Management
Postman-Style Interface with Strict Validation & Approval Workflow

Features:
- Minimum 500 words description (comprehensive technical documentation)
- 3+ sample requests (valid, edge, error cases)
- JSON Schema validation
- Parameters table (name, type, required, example, description)
- Domain tags (telecom, fft, mimo, encryption, drone, defence)
- Approval workflow: draft > review > approved
- Dataset generation ONLY for approved templates
"""

import json
from datetime import datetime, timezone
from typing import List, Optional
from uuid import UUID, uuid4

from fastapi import APIRouter, Depends, HTTPException, Request, status
from sqlalchemy import delete, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.v1.auth import get_current_user
from app.core.logger import logger
from app.core.postgres import get_db
from app.core.rate_limit import limiter
from app.models.database_models import ExpectedResponse, Metadata, Parameter, Template, User
from app.models.schemas.template_schemas import EnterpriseTemplateCreate as TemplateCreate
from app.models.schemas.template_schemas import EnterpriseTemplateResponse as TemplateResponse
from app.models.schemas.template_schemas import EnterpriseTemplateUpdate as TemplateUpdate
from app.models.schemas.template_schemas import (
    TemplateApprovalResponse,
    TemplateApprove,
    TemplateApproveBody,
    TemplateDraftCreate,
    TemplateDraftUpdate,
    TemplateReject,
    TemplateRejectBody,
    TemplateStatus,
    TemplateSubmitForReview,
    TemplateValidationError,
    TemplateValidationResponse,
)
from app.services.audit_service import get_audit_service

# Initialize rate limiter for template operations

router = APIRouter(prefix="/templates", tags=["Template Builder"])


# --- Helper Functions ---

def _example_text(value) -> Optional[str]:
    """parameters.example is a text column; numbers, booleans and objects arrive as JSON values."""
    if value is None or isinstance(value, str):
        return value
    return json.dumps(value)


def validate_uuid(template_id: str) -> UUID:
    """
    Validate and convert string to UUID.
    Raises HTTPException if invalid.
    """
    try:
        return UUID(template_id)
    except ValueError:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Invalid template ID format: '{template_id}'. Expected UUID format (e.g., '123e4567-e89b-12d3-a456-426614174000')"
        )


def _serialize_parameter(p) -> dict:
    if hasattr(p, "model_dump"):
        return p.model_dump()
    return {
        "name": p.name,
        "type": p.type,
        "required": bool(p.required),
        "example": p.example,
        "description": p.description,
    }


def _build_template_response(
    template: Template,
    metadata: Optional[Metadata],
    parameters: list,
    *,
    default_empty_samples: bool = False,
    endpoint_fallback: bool = True,
) -> TemplateResponse:
    sample_requests = template.sample_requests or [] if default_empty_samples else template.sample_requests
    sample_responses = template.sample_responses or [] if default_empty_samples else template.sample_responses
    endpoint = (template.endpoint or template.Field) if endpoint_fallback else template.endpoint
    return TemplateResponse(
        template_id=str(template.t_id),
        user_id=str(template.u_id),
        api_name=template.api_name,
        description=template.description,
        base_url=template.base_url,
        method=template.method,
        endpoint=endpoint,
        json_schema=template.json_schema,
        response_schema=template.response_schema,
        sample_requests=sample_requests,
        sample_responses=sample_responses,
        parameters=[_serialize_parameter(p) for p in parameters],
        domain_tags=template.domain_tags or [],
        expert_notes=metadata.expert_notes if metadata else None,
        status=metadata.status if metadata else TemplateStatus.DRAFT.value,
        auth_config=template.auth_config,
        headers=template.headers,
        rate_limit=template.rate_limit,
        assertions=template.assertions,
        created_at=template.created_at,
        updated_at=template.updated_at,
    )


async def _get_owned_template(
    db: AsyncSession,
    template_uuid: UUID,
    user_id: UUID,
    *,
    detail: str = "Template not found",
) -> Template:
    result = await db.execute(
        select(Template).where(Template.t_id == template_uuid, Template.u_id == user_id)
    )
    template = result.scalar_one_or_none()
    if not template:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=detail)
    return template


async def _find_owned_metadata(
    db: AsyncSession, template_uuid: UUID, user_id: UUID
) -> Optional[Metadata]:
    result = await db.execute(
        select(Metadata).where(Metadata.t_id == template_uuid, Metadata.u_id == user_id)
    )
    return result.scalar_one_or_none()


async def _get_owned_metadata(
    db: AsyncSession,
    template_uuid: UUID,
    user_id: UUID,
    *,
    detail: str = "Template not found",
) -> Metadata:
    metadata = await _find_owned_metadata(db, template_uuid, user_id)
    if not metadata:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=detail)
    return metadata


async def _get_template_name(db: AsyncSession, template_uuid: UUID) -> str:
    result = await db.execute(select(Template.api_name).where(Template.t_id == template_uuid))
    return result.scalar_one_or_none() or "Unknown"


async def _replace_parameters(
    db: AsyncSession, user_id: UUID, template_uuid: UUID, parameters: list
) -> None:
    await db.execute(delete(Parameter).where(Parameter.t_id == template_uuid))
    for param in parameters:
        db.add(
            Parameter(
                p_id=uuid4(),
                u_id=user_id,
                t_id=template_uuid,
                name=param.name,
                type=param.type,
                required=1 if param.required else 0,
                example=_example_text(param.example),
                description=param.description,
            )
        )


# --- Template CRUD ---

@router.post("/", response_model=TemplateResponse, status_code=status.HTTP_201_CREATED)
@limiter.limit("20/minute")  # Rate limit: 20 template creations per minute per IP
async def create_template(
    template_data: TemplateCreate,
    request: Request,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    """
    Create new API template with strict validation
    
    RATE LIMIT: 20 creations per minute per IP
    
    **Requirements:**
    - API name: 3-200 characters
    - Description: 100-5000 characters, MINIMUM 500 words
    - 3+ sample requests (at least 1 valid scenario)
    - 3+ sample responses
    - 1+ parameters with full specifications
    - 1+ domain tags
    - JSON Schema with proper structure
    
    **Template Status:**
    - Starts as 'draft'
    - Can be submitted for 'review'
    - Requires 'approved' status for dataset generation
    
    **Example:** See schema documentation for full FFT API example
    """
    try:
        # Create template in database
        new_template = Template(
            t_id=uuid4(),
            u_id=current_user.u_id,
            api_name=template_data.api_name,
            description=template_data.description,
            base_url=template_data.base_url,
            method=template_data.method.value,
            endpoint=template_data.endpoint,
            Field=template_data.endpoint,  # legacy column, kept in sync
            json_schema=template_data.json_schema,
            response_schema=template_data.response_schema,
            sample_requests=template_data.sample_requests,  # Already List[Dict]
            sample_responses=template_data.sample_responses,  # Already List[Dict]
            domain_tags=template_data.domain_tags,  # Already List[str]
            auth_config=template_data.auth_config,
            headers=template_data.headers,
            rate_limit=template_data.rate_limit,
            assertions=template_data.assertions
        )
        
        db.add(new_template)
        
        # Create parameters
        for param in template_data.parameters:
            new_param = Parameter(
                p_id=uuid4(),
                u_id=current_user.u_id,
                t_id=new_template.t_id,
                name=param.name,
                type=param.type,
                required=1 if param.required else 0,
                example=_example_text(param.example),
                description=param.description
            )
            db.add(new_param)
        
        # Create sample responses as expected_responses
        for idx, sample_resp in enumerate(template_data.sample_responses):
            expected_resp = ExpectedResponse(
                r_id=uuid4(),
                u_id=current_user.u_id,
                t_id=new_template.t_id,
                status=sample_resp.get('status_code', 200),
                fields=sample_resp.get('response_body', sample_resp)
            )
            db.add(expected_resp)
        
        # Create metadata with draft status
        metadata = Metadata(
            m_id=uuid4(),
            u_id=current_user.u_id,
            t_id=new_template.t_id,
            status=TemplateStatus.DRAFT.value,
            expert_notes=None
        )
        
        db.add(metadata)
        
        await db.commit()
        await db.refresh(new_template)
        
        logger.info(f"Template created: {new_template.api_name} (ID: {new_template.t_id}) by user {current_user.u_id}")

        return _build_template_response(new_template, metadata, template_data.parameters)
        
    except Exception as e:
        logger.error(f"Error creating template: {e}")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Failed to create template: {str(e)}"
        )


@router.post("/draft", response_model=TemplateResponse)
async def create_draft_template(
    template_data: TemplateDraftCreate,
    request: Request,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    """
    Create a draft template with relaxed validation
    
    This endpoint allows saving incomplete templates as drafts.
    All fields except api_name are optional.
    The template can be completed and submitted for review later.
    
    **Required:** Only `api_name` is required
    **Optional:** All other fields can be empty or partial
    """
    try:
        # Create template with defaults for missing fields
        new_template = Template(
            t_id=uuid4(),
            u_id=current_user.u_id,
            api_name=template_data.api_name,
            description=template_data.description or "",
            base_url=template_data.base_url or "",
            endpoint=template_data.endpoint or "/api",
            method=template_data.method.value if template_data.method else "POST",
            json_schema=template_data.json_schema or {},
            response_schema=template_data.response_schema,
            sample_requests=template_data.sample_requests or [],
            sample_responses=template_data.sample_responses or [],
            domain_tags=template_data.domain_tags or [],
            auth_config=template_data.auth_config,
            headers=template_data.headers,
            rate_limit=template_data.rate_limit,
            assertions=template_data.assertions
        )
        
        db.add(new_template)
        
        # Create parameters if provided
        for param in (template_data.parameters or []):
            new_param = Parameter(
                p_id=uuid4(),
                u_id=current_user.u_id,
                t_id=new_template.t_id,
                name=param.name,
                type=param.type,
                required=1 if param.required else 0,
                example=_example_text(param.example),
                description=param.description
            )
            db.add(new_param)
        
        # Create sample responses as expected_responses
        for idx, sample_resp in enumerate(template_data.sample_responses or []):
            expected_resp = ExpectedResponse(
                r_id=uuid4(),
                u_id=current_user.u_id,
                t_id=new_template.t_id,
                status=sample_resp.get('status_code', 200),
                fields=sample_resp.get('response_body', sample_resp)
            )
            db.add(expected_resp)
        
        # Create metadata with draft status
        metadata = Metadata(
            m_id=uuid4(),
            u_id=current_user.u_id,
            t_id=new_template.t_id,
            status=TemplateStatus.DRAFT.value,
            expert_notes=None
        )
        
        db.add(metadata)
        
        await db.commit()
        await db.refresh(new_template)
        
        logger.info(f"Draft template created: {new_template.api_name} (ID: {new_template.t_id}) by user {current_user.u_id}")

        return _build_template_response(
            new_template,
            metadata,
            template_data.parameters or [],
            endpoint_fallback=False,
        )
        
    except Exception as e:
        logger.error(f"Error creating draft template: {e}")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Failed to create draft template: {str(e)}"
        )


@router.put("/draft/{template_id}", response_model=TemplateResponse)
async def update_draft_template(
    template_id: str,
    template_data: TemplateDraftUpdate,
    request: Request,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    """
    Update a draft template with relaxed validation
    
    This endpoint allows updating incomplete templates.
    All fields are optional and there's no strict validation.
    Only works for templates in 'draft' or 'rejected' status.
    """
    try:
        template = await _get_owned_template(db, UUID(template_id), current_user.u_id)
        metadata = await _find_owned_metadata(db, template.t_id, current_user.u_id)

        editable_statuses = [TemplateStatus.DRAFT.value, TemplateStatus.REJECTED.value]
        if metadata and metadata.status not in editable_statuses:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail=f"Cannot edit template with status '{metadata.status}'. Only 'draft' or 'rejected' templates can be edited."
            )

        # Update fields (all optional)
        if template_data.api_name is not None:
            template.api_name = template_data.api_name
        if template_data.description is not None:
            template.description = template_data.description
        if template_data.base_url is not None:
            template.base_url = template_data.base_url
        if template_data.method is not None:
            template.method = template_data.method.value
        if template_data.endpoint is not None:
            template.endpoint = template_data.endpoint
            template.Field = template_data.endpoint  # legacy column, kept in sync
        if template_data.json_schema is not None:
            template.json_schema = template_data.json_schema
        if template_data.response_schema is not None:
            template.response_schema = template_data.response_schema
        if template_data.sample_requests is not None:
            template.sample_requests = template_data.sample_requests
        if template_data.sample_responses is not None:
            template.sample_responses = template_data.sample_responses
        if template_data.domain_tags is not None:
            template.domain_tags = template_data.domain_tags
        if template_data.auth_config is not None:
            template.auth_config = template_data.auth_config
        if template_data.headers is not None:
            template.headers = template_data.headers
        if template_data.rate_limit is not None:
            template.rate_limit = template_data.rate_limit
        if template_data.assertions is not None:
            template.assertions = template_data.assertions

        template.updated_at = datetime.now(timezone.utc).replace(tzinfo=None)

        if template_data.parameters is not None:
            await _replace_parameters(db, current_user.u_id, template.t_id, template_data.parameters)

        await db.commit()
        await db.refresh(template)

        logger.info(f"Draft template updated: {template.api_name} (ID: {template.t_id}) by user {current_user.u_id}")

        params_result = await db.execute(
            select(Parameter).where(Parameter.t_id == template.t_id)
        )
        return _build_template_response(
            template, metadata, params_result.scalars().all(), endpoint_fallback=False
        )
        
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error updating draft template: {e}")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Failed to update draft template: {str(e)}"
        )


@router.get("/", response_model=List[TemplateResponse])
async def list_templates(
    status_filter: Optional[str] = None,
    domain_tag: Optional[str] = None,
    security_level: Optional[str] = None,
    skip: int = 0,
    limit: int = 100,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    """
    List all templates for current user with optional filters
    
    **Filters:**
    - `status_filter`: draft, review, approved, rejected
    - `domain_tag`: telecom, fft, encryption, drone, etc.
    - `security_level`: public, internal, secret, highly-restricted
    - `skip`: Pagination offset
    - `limit`: Max results (default 100)
    """
    try:
        # Multi-tenant isolation: every query is scoped strictly to the
        # authenticated user — users can NEVER see another user's templates.
        if status_filter:
            # INNER JOIN with explicit condition (matches pattern used in stats endpoint)
            # Only return templates whose Metadata.status matches the filter
            query = (
                select(Template)
                .join(Metadata, Template.t_id == Metadata.t_id)
                .where(
                    Template.u_id == current_user.u_id,
                    Metadata.status == status_filter
                )
            )
        else:
            # No status filter — return all of the user's templates
            query = select(Template).where(Template.u_id == current_user.u_id)

        # Add pagination
        query = query.offset(skip).limit(limit)
        
        result = await db.execute(query)
        templates = result.scalars().all()

        if domain_tag:
            templates = [t for t in templates if domain_tag in (t.domain_tags or [])]

        template_ids = [t.t_id for t in templates]
        meta_by_tid: dict[UUID, Metadata] = {}
        params_by_tid: dict[UUID, list[Parameter]] = {}
        if template_ids:
            meta_rows = (
                await db.execute(
                    select(Metadata).where(
                        Metadata.t_id.in_(template_ids),
                        Metadata.u_id == current_user.u_id,
                    )
                )
            ).scalars().all()
            meta_by_tid = {m.t_id: m for m in meta_rows}

            param_rows = (
                await db.execute(select(Parameter).where(Parameter.t_id.in_(template_ids)))
            ).scalars().all()
            for p in param_rows:
                params_by_tid.setdefault(p.t_id, []).append(p)

        return [
            _build_template_response(
                t,
                meta_by_tid.get(t.t_id),
                params_by_tid.get(t.t_id, []),
                default_empty_samples=True,
            )
            for t in templates
        ]
        
    except Exception as e:
        logger.error(f"Error listing templates: {e}")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Failed to list templates: {str(e)}"
        )


@router.get("/stats")
async def get_template_stats(
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db)
):
    """
    Get statistics about templates
    
    Returns:
        Template statistics including counts by status and domain tags
    """
    try:
        user_id = current_user.u_id
        total = (
            await db.execute(select(func.count(Template.t_id)).where(Template.u_id == user_id))
        ).scalar() or 0
        grouped = await db.execute(
            select(Metadata.status, func.count(Metadata.m_id))
            .join(Template, Template.t_id == Metadata.t_id)
            .where(Template.u_id == user_id)
            .group_by(Metadata.status)
        )
        counts = dict(grouped.all())

        return {
            "total_templates": total,
            "by_status": {
                "draft": counts.get(TemplateStatus.DRAFT.value, 0),
                "review": counts.get(TemplateStatus.REVIEW.value, 0),
                "approved": counts.get(TemplateStatus.APPROVED.value, 0),
                "rejected": counts.get(TemplateStatus.REJECTED.value, 0),
            },
        }
        
    except Exception as e:
        logger.error(f"Error getting template stats: {e}", exc_info=True)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Failed to get template stats: {str(e)}"
        )


@router.get("/{template_id}", response_model=TemplateResponse)
async def get_template(
    template_id: str,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    """Get template by ID"""
    try:
        validated_id = validate_uuid(template_id)
        template = await _get_owned_template(db, validated_id, current_user.u_id)
        metadata = await _find_owned_metadata(db, template.t_id, current_user.u_id)
        params_result = await db.execute(
            select(Parameter).where(Parameter.t_id == template.t_id)
        )
        return _build_template_response(
            template, metadata, params_result.scalars().all(), default_empty_samples=True
        )
        
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error getting template: {e}")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Failed to get template: {str(e)}"
        )


@router.put("/{template_id}", response_model=TemplateResponse)
async def update_template(
    template_id: str,
    template_data: TemplateUpdate,
    request: Request,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    """
    Update existing template (draft or rejected status only)
    
    Templates can only be edited while in 'draft' or 'rejected' status.
    Once submitted for review or approved, create a new version instead.
    """
    try:
        template = await _get_owned_template(db, UUID(template_id), current_user.u_id)
        metadata = await _find_owned_metadata(db, template.t_id, current_user.u_id)

        editable_statuses = [TemplateStatus.DRAFT.value, TemplateStatus.REJECTED.value]
        if metadata and metadata.status not in editable_statuses:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail=f"Cannot edit template with status '{metadata.status}'. Only 'draft' or 'rejected' templates can be edited."
            )

        # Update fields
        if template_data.api_name:
            template.api_name = template_data.api_name
        if template_data.description:
            template.description = template_data.description
        if template_data.base_url:
            template.base_url = template_data.base_url
        if template_data.method:
            template.method = template_data.method.value
        if template_data.endpoint:
            template.endpoint = template_data.endpoint
            template.Field = template_data.endpoint  # legacy column, kept in sync
        if template_data.json_schema:
            template.json_schema = template_data.json_schema
        if template_data.response_schema is not None:
            template.response_schema = template_data.response_schema
        if template_data.sample_requests:
            template.sample_requests = template_data.sample_requests
        if template_data.sample_responses:
            template.sample_responses = template_data.sample_responses
        if template_data.domain_tags:
            template.domain_tags = template_data.domain_tags
        if template_data.auth_config is not None:
            template.auth_config = template_data.auth_config
        if template_data.headers is not None:
            template.headers = template_data.headers
        if template_data.rate_limit is not None:
            template.rate_limit = template_data.rate_limit
        if template_data.assertions is not None:
            template.assertions = template_data.assertions

        template.updated_at = datetime.now(timezone.utc).replace(tzinfo=None)

        if template_data.parameters:
            await _replace_parameters(db, current_user.u_id, template.t_id, template_data.parameters)
        
        await db.commit()
        await db.refresh(template)
        
        logger.info(f"Template updated: {template.api_name} (ID: {template.t_id})")
        
        # Audit log
        audit_service = get_audit_service()
        changes = {}
        if template_data.api_name:
            changes["api_name"] = {"new": template_data.api_name}
        if template_data.description:
            changes["description"] = {"updated": True}
        if template_data.domain_tags:
            changes["domain_tags"] = {"new": template_data.domain_tags}
        
        await audit_service.log_template_updated(
            db=db,
            user_id=current_user.u_id,
            template_id=template.t_id,
            changes=changes,
            request=request
        )
        
        # Return updated template
        return await get_template(template_id, db, current_user)
        
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error updating template: {e}")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Failed to update template: {str(e)}"
        )


@router.delete("/{template_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_template(
    template_id: str,
    request: Request,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    """
    Delete template (draft status only)
    
    Only templates in 'draft' status can be deleted.
    Approved templates are archived instead.
    """
    try:
        # Get template
        result = await db.execute(
            select(Template).where(
                Template.t_id == UUID(template_id),
                Template.u_id == current_user.u_id
            )
        )
        template = result.scalar_one_or_none()
        
        if not template:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Template not found"
            )
        
        # Check status
        metadata_result = await db.execute(
            select(Metadata).where(Metadata.t_id == template.t_id, Metadata.u_id == current_user.u_id)
        )
        metadata = metadata_result.scalar_one_or_none()
        
        if metadata and metadata.status != TemplateStatus.DRAFT.value:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail=f"Cannot delete template with status '{metadata.status}'. Only 'draft' templates can be deleted."
            )
        
        # Audit log before deletion
        audit_service = get_audit_service()
        template_name = template.api_name
        template_id_for_log = template.t_id
        
        # Delete template (cascade will delete related records)
        await db.delete(template)
        await db.commit()
        
        logger.info(f"Template deleted: {template_name} (ID: {template_id_for_log})")
        
        # Audit log after successful deletion
        await audit_service.log_template_deleted(
            db=db,
            user_id=current_user.u_id,
            template_id=template_id_for_log,
            template_name=template_name,
            request=request
        )
        
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error deleting template: {e}")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Failed to delete template: {str(e)}"
        )


# --- Internal Validation Helper ---

def _validate_template_fields(
    template: TemplateResponse,
    *,
    detailed: bool = False,
) -> TemplateValidationResponse:
    """Evaluate strict template readiness rules shared by submission and GET /validate."""
    errors: List[TemplateValidationError] = []
    warnings: List[str] = []

    description = template.description or ""
    word_count = len(description.split())
    if word_count < 500:
        errors.append(TemplateValidationError(
            field="description",
            error=(
                f"Description has only {word_count} words (minimum 500 required for comprehensive documentation)"
                if detailed else f"Description has only {word_count} words (minimum 500 required)"
            ),
            suggestion=(
                "Add comprehensive details: purpose, use cases, technical architecture, integration patterns, "
                "security considerations, error handling, performance characteristics, versioning, rate limiting, and monitoring"
                if detailed else "Add comprehensive details about the API"
            ),
        ))

    sample_requests = template.sample_requests or []
    if len(sample_requests) < 3:
        errors.append(TemplateValidationError(
            field="sample_requests",
            error=f"Only {len(sample_requests)} sample requests (minimum 3 required)",
            suggestion="Add at least 3 samples: 1 valid, 1 edge case, 1 error case",
        ))
    elif detailed:
        scenarios = [req.get("scenario", "valid") for req in sample_requests]
        if "valid" not in scenarios:
            warnings.append("No sample request marked as 'valid' scenario")
        if "edge_case" not in scenarios and "error_case" not in scenarios:
            warnings.append("Consider adding edge case or error case samples")

    sample_responses = template.sample_responses or []
    if len(sample_responses) < 3:
        errors.append(TemplateValidationError(
            field="sample_responses",
            error=f"Only {len(sample_responses)} sample responses (minimum 3 required)",
            suggestion="Add expected responses matching your sample requests",
        ))

    parameters = template.parameters or []
    if len(parameters) < 1:
        errors.append(TemplateValidationError(
            field="parameters",
            error="No parameters defined (minimum 1 required)",
            suggestion="Add parameter table with: name, type, required, example, description",
        ))

    domain_tags = template.domain_tags or []
    if len(domain_tags) < 1:
        errors.append(TemplateValidationError(
            field="domain_tags",
            error="No domain tags specified (minimum 1 required)",
            suggestion="Add relevant tags: telecom, fft, encryption, drone, etc.",
        ))

    json_schema = template.json_schema or {}
    if not json_schema.get("type"):
        errors.append(TemplateValidationError(
            field="json_schema",
            error="JSON Schema missing 'type' field",
            suggestion="Add 'type' field (e.g., 'object', 'array')",
        ))

    can_generate = False
    if detailed:
        can_generate = template.status == TemplateStatus.APPROVED.value
        status_warnings = {
            TemplateStatus.DRAFT.value: "Template is in 'draft' status. Submit for review to enable dataset generation.",
            TemplateStatus.REVIEW.value: "Template is under expert review. Waiting for approval.",
            TemplateStatus.REJECTED.value: "Template was rejected. Please revise and re-submit.",
        }
        if template.status in status_warnings:
            warnings.append(status_warnings[template.status])

    return TemplateValidationResponse(
        is_valid=len(errors) == 0,
        errors=errors,
        warnings=warnings,
        can_generate_dataset=can_generate,
    )


async def _validate_template_internal(
    template_id: str, db: AsyncSession, current_user: User
) -> TemplateValidationResponse:
    """Validate template before allowing submission for review."""
    template = await get_template(template_id, db, current_user)
    return _validate_template_fields(template, detailed=False)


# ============= APPROVAL WORKFLOW =============

@router.post("/{template_id}/submit", response_model=TemplateApprovalResponse)
@limiter.limit("30/minute")  # Rate limit: 30 submissions per minute per IP
async def submit_template_for_review(
    template_id: str,
    request: Request,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    """
    Submit template for expert review (simplified endpoint)
    
    RATE LIMIT: 30 submissions per minute per IP
    
    Changes status from 'draft' or 'rejected' to 'review'.
    Template cannot be edited while in review.
    """
    try:
        # Get template to verify ownership
        template_result = await db.execute(
            select(Template).where(
                Template.t_id == UUID(template_id),
                Template.u_id == current_user.u_id
            )
        )
        template = template_result.scalar_one_or_none()
        
        if not template:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Template not found or access denied"
            )
        
        # Validate template with strict requirements
        validation = await _validate_template_internal(template_id, db, current_user)
        
        if not validation.is_valid:
            # Build readable error message
            error_messages = [f"• {err.field}: {err.error}" for err in validation.errors]
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail={
                    "message": "Template validation failed. Please fix the following issues:",
                    "errors": error_messages,
                    "warnings": validation.warnings
                }
            )
        
        # Get metadata
        metadata_result = await db.execute(
            select(Metadata).where(Metadata.t_id == UUID(template_id), Metadata.u_id == current_user.u_id)
        )
        metadata = metadata_result.scalar_one_or_none()
        
        if not metadata:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Template metadata not found"
            )
        
        if metadata.status not in [TemplateStatus.DRAFT.value, TemplateStatus.REJECTED.value]:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"Cannot submit template with status '{metadata.status}'. Only 'draft' or 'rejected' templates can be submitted."
            )
        
        # Update status
        metadata.status = TemplateStatus.REVIEW.value
        metadata.submitted_at = datetime.now(timezone.utc)
        metadata.updated_at = datetime.now(timezone.utc)
        
        await db.commit()
        
        logger.info(f"Template submitted for review: {template_id} by user {current_user.u_id}")
        
        # Audit log
        audit_service = get_audit_service()
        await audit_service.log_template_submitted_for_review(
            db=db,
            user_id=current_user.u_id,
            template_id=UUID(template_id),
            template_name=template.api_name,
            request=request
        )
        
        return TemplateApprovalResponse(
            template_id=template_id,
            status=TemplateStatus.REVIEW.value,
            message="Template submitted for expert review",
            timestamp=datetime.now(timezone.utc)
        )
        
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error submitting template for review: {e}")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Failed to submit template: {str(e)}"
        )


@router.post("/{template_id}/submit-review", response_model=TemplateApprovalResponse)
async def submit_for_review(
    template_id: str,
    submission_data: TemplateSubmitForReview,
    request: Request,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    """
    Submit template for expert review
    
    Changes status from 'draft' to 'review'.
    Template cannot be edited while in review.
    """
    try:
        # Validate template
        validation = await validate_template(template_id, db, current_user)
        
        if not validation.is_valid:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail={
                    "message": "Template validation failed",
                    "errors": [err.model_dump() for err in validation.errors],
                    "warnings": validation.warnings
                }
            )
        
        # Get metadata
        metadata_result = await db.execute(
            select(Metadata).where(Metadata.t_id == UUID(template_id), Metadata.u_id == current_user.u_id)
        )
        metadata = metadata_result.scalar_one_or_none()
        
        if not metadata:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Template metadata not found"
            )
        
        if metadata.status != TemplateStatus.DRAFT.value:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"Template already in '{metadata.status}' status. Only 'draft' templates can be submitted."
            )
        
        # Update status
        metadata.status = TemplateStatus.REVIEW.value
        metadata.submitted_at = datetime.now(timezone.utc)
        metadata.updated_at = datetime.now(timezone.utc)
        
        if submission_data.comments:
            metadata.remarks = submission_data.comments
        
        await db.commit()
        
        logger.info(f"Template submitted for review: {template_id} by user {current_user.u_id}")
        
        # Audit log
        audit_service = get_audit_service()
        template_result = await db.execute(select(Template).where(Template.t_id == UUID(template_id)))
        template = template_result.scalar_one_or_none()
        await audit_service.log_template_submitted_for_review(
            db=db,
            user_id=current_user.u_id,
            template_id=UUID(template_id),
            template_name=template.api_name if template else "Unknown",
            request=request
        )
        
        return TemplateApprovalResponse(
            template_id=template_id,
            status=TemplateStatus.REVIEW.value,
            message="Template submitted for expert review",
            timestamp=datetime.now(timezone.utc)
        )
        
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error submitting template for review: {e}")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Failed to submit template: {str(e)}"
        )


async def _approve_template_impl(
    template_id: str,
    db: AsyncSession,
    current_user: User,
    request: Request,
    *,
    confidence: Optional[float] = None,
    expert_notes: Optional[str] = None,
    apply_metadata_fields: bool = False,
) -> TemplateApprovalResponse:
    template_uuid = UUID(template_id)
    metadata = await _get_owned_metadata(db, template_uuid, current_user.u_id)

    if metadata.status == TemplateStatus.APPROVED.value:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Template is already approved",
        )

    metadata.status = TemplateStatus.APPROVED.value
    if apply_metadata_fields:
        metadata.confidence = confidence
        metadata.expert_notes = expert_notes
    metadata.approved_by = current_user.u_id
    metadata.approved_at = datetime.now(timezone.utc)
    metadata.updated_at = datetime.now(timezone.utc)
    await db.commit()

    logger.info(f"Template approved: {template_id} by expert {current_user.u_id}")

    template_name = await _get_template_name(db, template_uuid)
    await get_audit_service().log_template_approved(
        db=db,
        user_id=metadata.u_id,
        template_id=template_uuid,
        template_name=template_name,
        approver_id=current_user.u_id,
        request=request,
    )

    return TemplateApprovalResponse(
        template_id=template_id,
        status=TemplateStatus.APPROVED.value,
        message="Template approved for dataset generation",
        approved_by=str(current_user.u_id),
        timestamp=datetime.now(timezone.utc),
    )


async def _reject_template_impl(
    template_id: str,
    rejection_reason: str,
    db: AsyncSession,
    current_user: User,
    request: Request,
    *,
    improvement_suggestions: Optional[str] = None,
    message_sep: str = " - ",
) -> TemplateApprovalResponse:
    template_uuid = UUID(template_id)
    metadata = await _get_owned_metadata(db, template_uuid, current_user.u_id)

    if metadata.status != TemplateStatus.REVIEW.value:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Template must be in 'review' status. Current status: '{metadata.status}'",
        )

    metadata.status = TemplateStatus.REJECTED.value
    metadata.remarks = f"REJECTED: {rejection_reason}"
    if improvement_suggestions:
        metadata.expert_notes = improvement_suggestions
    metadata.rejected_by = current_user.u_id
    metadata.rejected_at = datetime.now(timezone.utc)
    metadata.updated_at = datetime.now(timezone.utc)
    await db.commit()

    logger.info(f"Template rejected: {template_id} by expert {current_user.u_id}")

    template_name = await _get_template_name(db, template_uuid)
    await get_audit_service().log_template_rejected(
        db=db,
        user_id=metadata.u_id,
        template_id=template_uuid,
        template_name=template_name,
        rejector_id=current_user.u_id,
        reason=rejection_reason,
        request=request,
    )

    return TemplateApprovalResponse(
        template_id=template_id,
        status=TemplateStatus.REJECTED.value,
        message=f"Template rejected{message_sep}{rejection_reason}",
        rejected_by=str(current_user.u_id),
        timestamp=datetime.now(timezone.utc),
    )


@router.post("/{template_id}/approve", response_model=TemplateApprovalResponse)
@limiter.limit("50/minute")  # Rate limit: 50 approvals per minute per IP
async def approve_template_by_id(
    template_id: str,
    request: Request,
    approval_body: Optional[TemplateApproveBody] = None,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    """
    Approve template (Expert users only - simplified endpoint)
    
    RATE LIMIT: 50 approvals per minute per IP
    
    Changes status from 'review' to 'approved'.
    Only approved templates can generate datasets.
    
    **Requires:** the caller owns the template (tenancy: nobody acts on another user's template)
    """
    try:
        return await _approve_template_impl(template_id, db, current_user, request)
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error approving template: {e}")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Failed to approve template: {str(e)}"
        )


@router.post("/approve", response_model=TemplateApprovalResponse)
async def approve_template(
    approval_data: TemplateApprove,
    request: Request,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    """
    Approve template (Expert users only - legacy endpoint with body)
    
    Changes status from 'review' to 'approved'.
    Only approved templates can generate datasets.
    
    **Requires:** the caller owns the template (tenancy: nobody acts on another user's template)
    **Deprecated:** Use POST /{template_id}/approve instead
    """
    try:
        return await _approve_template_impl(
            approval_data.template_id,
            db,
            current_user,
            request,
            confidence=approval_data.confidence,
            expert_notes=approval_data.expert_notes,
            apply_metadata_fields=True,
        )
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error approving template: {e}")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Failed to approve template: {str(e)}"
        )


@router.post("/{template_id}/reject", response_model=TemplateApprovalResponse)
async def reject_template_by_id(
    template_id: str,
    request: Request,
    rejection_body: Optional[TemplateRejectBody] = None,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    """
    Reject template (Expert users only - simplified endpoint)
    
    Changes status from 'review' to 'rejected'.
    Template can be revised and re-submitted.
    
    **Requires:** the caller owns the template (tenancy: nobody acts on another user's template)
    """
    try:
        reason = (
            rejection_body.rejection_reason
            if rejection_body and rejection_body.rejection_reason
            else "Template requires revision"
        )
        return await _reject_template_impl(
            template_id, reason, db, current_user, request, message_sep=" - "
        )
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error rejecting template: {e}")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Failed to reject template: {str(e)}"
        )


@router.post("/reject", response_model=TemplateApprovalResponse)
async def reject_template(
    rejection_data: TemplateReject,
    request: Request,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    """
    Reject template with reasons (Expert users only - legacy endpoint with body)
    
    Changes status from 'review' to 'rejected'.
    Template can be revised and re-submitted.
    
    **Requires:** the caller owns the template (tenancy: nobody acts on another user's template)
    **Deprecated:** Use POST /{template_id}/reject instead
    """
    try:
        return await _reject_template_impl(
            rejection_data.template_id,
            rejection_data.rejection_reason,
            db,
            current_user,
            request,
            improvement_suggestions=rejection_data.improvement_suggestions,
            message_sep=": ",
        )
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error rejecting template: {e}")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Failed to reject template: {str(e)}"
        )


@router.post("/{template_id}/disable", response_model=TemplateApprovalResponse)
async def disable_template(
    template_id: str,
    request: Request,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    """
    Disable an approved template (Expert users only)
    
    Changes status from 'approved' to 'draft', making it unavailable 
    for dataset generation until re-approved.
    
    **Requires:** the caller owns the template (tenancy: nobody acts on another user's template)
    """
    try:
        # Get metadata
        metadata_result = await db.execute(
            select(Metadata).where(Metadata.t_id == UUID(template_id), Metadata.u_id == current_user.u_id)
        )
        metadata = metadata_result.scalar_one_or_none()
        
        if not metadata:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Template not found"
            )
        
        if metadata.status != TemplateStatus.APPROVED.value:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"Template must be in 'approved' status to disable. Current status: '{metadata.status}'"
            )
        
        # Disable template (revert to draft)
        metadata.status = TemplateStatus.DRAFT.value
        metadata.remarks = f"DISABLED: Template disabled by expert on {datetime.now(timezone.utc).isoformat()}"
        metadata.updated_at = datetime.now(timezone.utc)
        
        await db.commit()
        
        logger.info(f"Template disabled: {template_id} by expert {current_user.u_id}")
        
        # Audit log
        audit_service = get_audit_service()
        template_result = await db.execute(select(Template).where(Template.t_id == UUID(template_id)))
        template = template_result.scalar_one_or_none()
        await audit_service.log_action(
            db=db,
            action="template_disabled",
            user_id=current_user.u_id,
            resource_type="template",
            resource_id=template_id,
            details=f"Template '{template.api_name if template else 'Unknown'}' disabled by expert",
            request=request
        )
        
        return TemplateApprovalResponse(
            template_id=template_id,
            status=TemplateStatus.DRAFT.value,
            message="Template disabled - reverted to draft status",
            rejected_by=str(current_user.u_id),
            timestamp=datetime.now(timezone.utc)
        )
        
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error disabling template: {e}")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Failed to disable template: {str(e)}"
        )


@router.post("/{template_id}/enable", response_model=TemplateApprovalResponse)
async def enable_template(
    template_id: str,
    request: Request,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    """
    Re-enable a disabled template (sets status back to approved)
    
    This allows templates that were previously approved and then disabled
    to be re-enabled without going through the full review process again.
    
    **Requires:** the caller owns the template (tenancy: nobody acts on another user's template)
    """
    try:
        # Get metadata
        metadata_result = await db.execute(
            select(Metadata).where(Metadata.t_id == UUID(template_id), Metadata.u_id == current_user.u_id)
        )
        metadata = metadata_result.scalar_one_or_none()
        
        if not metadata:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Template not found"
            )
        
        # Check if template was previously approved (look for DISABLED in remarks)
        if metadata.status != TemplateStatus.DRAFT.value:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"Template must be in 'draft' status to enable. Current status: '{metadata.status}'"
            )
        
        # Enable template (set back to approved)
        metadata.status = TemplateStatus.APPROVED.value
        metadata.remarks = f"ENABLED: Template re-enabled by expert on {datetime.now(timezone.utc).isoformat()}"
        metadata.updated_at = datetime.now(timezone.utc)
        
        await db.commit()
        
        logger.info(f"Template enabled: {template_id} by expert {current_user.u_id}")
        
        # Audit log
        audit_service = get_audit_service()
        template_result = await db.execute(select(Template).where(Template.t_id == UUID(template_id)))
        template = template_result.scalar_one_or_none()
        await audit_service.log_action(
            db=db,
            action="template_enabled",
            user_id=current_user.u_id,
            resource_type="template",
            resource_id=template_id,
            details=f"Template '{template.api_name if template else 'Unknown'}' re-enabled by expert",
            request=request
        )
        
        return TemplateApprovalResponse(
            template_id=template_id,
            status=TemplateStatus.APPROVED.value,
            message="Template enabled - now available for dataset generation",
            approved_by=str(current_user.u_id),
            timestamp=datetime.now(timezone.utc)
        )
        
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error enabling template: {e}")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Failed to enable template: {str(e)}"
        )


@router.post("/{template_id}/toggle-visibility", response_model=TemplateApprovalResponse)
async def toggle_template_visibility(
    template_id: str,
    request: Request,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    """
    Toggle template visibility for dataset generation (Simple ON/OFF)
    
    - ON (approved): Template visible in dataset page, can generate datasets
    - OFF (draft): Template hidden from dataset page, cannot generate datasets
    
    This is a simplified workflow that replaces the submit/review/approve process.
    User can directly toggle their own templates without expert approval.
    """
    try:
        # Validate UUID format
        validated_id = validate_uuid(template_id)
        
        # Get template to verify ownership
        template_result = await db.execute(
            select(Template).where(
                Template.t_id == validated_id,
                Template.u_id == current_user.u_id
            )
        )
        template = template_result.scalar_one_or_none()
        
        if not template:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Template not found or access denied"
            )
        
        # Get metadata
        metadata_result = await db.execute(
            select(Metadata).where(Metadata.t_id == validated_id, Metadata.u_id == current_user.u_id)
        )
        metadata = metadata_result.scalar_one_or_none()
        
        if not metadata:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Template metadata not found"
            )
        
        # Toggle status: draft <-> approved
        if metadata.status == TemplateStatus.APPROVED.value:
            # Turn OFF - hide from dataset page
            metadata.status = TemplateStatus.DRAFT.value
            new_status = TemplateStatus.DRAFT.value
            message = "Template hidden from dataset page"
            action = "template_visibility_off"
        else:
            # Turn ON - show in dataset page (from draft, rejected, or review)
            metadata.status = TemplateStatus.APPROVED.value
            metadata.approved_by = current_user.u_id
            metadata.approved_at = datetime.now(timezone.utc).replace(tzinfo=None)
            new_status = TemplateStatus.APPROVED.value
            message = "Template now visible in dataset page"
            action = "template_visibility_on"
        
        metadata.updated_at = datetime.now(timezone.utc).replace(tzinfo=None)
        await db.commit()
        
        logger.info(f"Template visibility toggled: {template_id} -> {new_status} by user {current_user.u_id}")
        
        # Audit log
        audit_service = get_audit_service()
        await audit_service.log_action(
            db=db,
            action=action,
            user_id=current_user.u_id,
            resource_type="template",
            resource_id=validated_id,
            metadata_={"details": f"Template '{template.api_name}' visibility set to {'ON' if new_status == 'approved' else 'OFF'}"},
            request=request
        )
        
        return TemplateApprovalResponse(
            template_id=template_id,
            status=new_status,
            message=message,
            approved_by=str(current_user.u_id) if new_status == TemplateStatus.APPROVED.value else None,
            timestamp=datetime.now(timezone.utc)
        )
        
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error toggling template visibility: {e}")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Failed to toggle template visibility: {str(e)}"
        )


# ============= VALIDATION =============

@router.get("/{template_id}/validate", response_model=TemplateValidationResponse)
async def validate_template(
    template_id: str,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    """
    Validate template against all requirements
    
    Checks:
    - Description word count (500+ words for comprehensive documentation)
    - Sample requests count (3+ required)
    - Sample responses count (3+ required)
    - Parameters count (1+ required)
    - Domain tags count (1+ required)
    - JSON Schema structure
    - Scenario coverage (valid + edge/error cases)
    """
    try:
        template = await get_template(template_id, db, current_user)
        return _validate_template_fields(template, detailed=True)

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error validating template: {e}")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Failed to validate template: {str(e)}"
        )
