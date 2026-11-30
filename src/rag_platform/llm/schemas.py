"""Generator output: `{answer, claims[{text, chunk_ids, quote}], abstain}`."""

from pydantic import BaseModel, ConfigDict, Field


class Claim(BaseModel):
    model_config = ConfigDict(extra="forbid")

    text: str = Field(min_length=1, max_length=1000)
    chunk_ids: list[str] = Field(min_length=1, max_length=8)
    quote: str = Field(min_length=1, max_length=1000)


class GenerationOutput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    answer: str = Field(default="", max_length=4000)
    claims: list[Claim] = Field(default_factory=list, max_length=6)
    abstain: bool = False
