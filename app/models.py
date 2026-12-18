from decimal import Decimal
from typing import Annotated

from pydantic import BaseModel, BeforeValidator, ConfigDict
import re


def decimal_text(value):
    if not isinstance(value, str) or not re.fullmatch(r"(?:0|[1-9][0-9]{0,15})(?:\.[0-9]{1,8})?", value):
        raise ValueError("Use an unsigned decimal string, up to 16 whole and 8 fractional digits")
    return Decimal(value)


Money = Annotated[Decimal, BeforeValidator(decimal_text, json_schema_input_type=str)]


class Input(BaseModel):
    model_config = ConfigDict(extra="forbid")
