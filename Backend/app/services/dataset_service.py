"""
Dataset Service - Validation utilities for dataset generation
==============================================================
Provides validation functions for template parameters and generation settings.
Dataset generation is handled directly in the API endpoint (app/api/v1/datasets.py).
"""

from typing import Dict, List

# =============================================================================
# VALIDATION FUNCTIONS
# =============================================================================

def validate_template_parameters(parameters: List[Dict], values: Dict) -> None:
    """
    Validate that all required template parameters are provided.
    
    Args:
        parameters: List of parameter definitions from template
        values: Dictionary of provided values
        
    Raises:
        ValueError: If a required parameter is missing
    """
    for param in parameters:
        param_name = param.get("name", "")
        is_required = param.get("is_required", False)
        
        if is_required and param_name not in values:
            raise ValueError(f"Required parameter '{param_name}' is missing")
