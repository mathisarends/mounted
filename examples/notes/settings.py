from pydantic import Field, FilePath, SecretStr

from mounted.settings import Settings


class NotesSettings(Settings):
    database_url: SecretStr
    public_key_file: FilePath
    issuer: str = Field(min_length=1)
    audience: str = Field(min_length=1)
    docs: bool = True
