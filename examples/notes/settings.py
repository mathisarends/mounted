from pydantic import Field, FilePath, SecretStr

from mounted.settings import Settings


class NotesSettings(Settings):
    database_url: SecretStr
    public_key_file: FilePath
    issuer: str = Field(min_length=1)
    audience: str = Field(min_length=1)
    docs: bool = True
    allowed_hosts: list[str] = Field(default=["localhost", "127.0.0.1"], min_length=1)
    rate_burst: int = Field(default=60, ge=1)
    rate_per_second: float = Field(default=10, gt=0)
    max_body: int = Field(default=1048576, ge=1)
