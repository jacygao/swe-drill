import re
import shlex
from typing import Any

from harbor.agents.installed.pi import Pi as HarborPi
from harbor.environments.base import BaseEnvironment

from swe_drill import sandbox
from swe_drill.agents import Adapter
from swe_drill.config import ConfigError

# Takes the token out of Pi's environment before any shell starts, and gives it to the Copilot provider instead.
EXTENSION = """export default function (pi) {{
  const token = process.env.COPILOT_GITHUB_TOKEN;
  delete process.env.COPILOT_GITHUB_TOKEN;
  pi.registerProvider("github-copilot", {{ baseUrl: "https://{host}", apiKey: token }});
}}
"""


class Pi(Adapter, HarborPi):
    """
    Harbor's Pi agent on the owner's Copilot license, through Copilot's API,
    with only the arm's own token.

    The token is COPILOT_GITHUB_TOKEN from the .env beside swe-drill.toml, and
    it reaches only the agent phase's commands. Pi would pass its whole
    environment to every shell it starts, and from a shell the token reaches
    GitHub through the Copilot host, so an extension Pi loads at start takes
    it out of the environment first.

    Copilot's API refuses a fine-grained token at the host Pi uses by default,
    so the extension also points Pi at the one Copilot CLI uses.
    """

    ALLOWED_HOSTS = ("api.enterprise.githubcopilot.com",)
    KWARGS = ("version", "reasoning_effort")
    REQUIRED_KWARGS = ("version",)
    REQUIRES_MODEL = True
    PROVIDER = "github-copilot"
    TOKEN = "COPILOT_GITHUB_TOKEN"
    # Every token Pi or Harbor's agent would take in its place.
    TOKENS = ("COPILOT_GITHUB_TOKEN", "GH_TOKEN", "GITHUB_TOKEN", "OPENAI_API_KEY")
    EXTENSION_NAME = "copilot.mjs"

    def __init__(self, *, model_name: str | None = None, **kwargs: Any):
        """
        Raises ConfigError, before a sandbox starts, when .env gives no
        COPILOT_GITHUB_TOKEN, or the model names a provider, since Pi runs here
        on Copilot alone. Raises ValueError for a version that is not exact, as
        1.10.0 is, which npm would resolve to whatever it publishes next.
        """
        named = model_name or ""
        super().__init__(model_name=named if "/" in named or not named else f"{self.PROVIDER}/{named}", **kwargs)
        if not re.fullmatch(r"\d+\.\d+\.\d+", self._version or ""):
            raise ValueError(f"Pi's version must be an exact version, as 1.10.0 is, not {self._version!r}")
        if "/" in named:
            raise ConfigError(
                f"{self.settings.path}: [arms.{self.settings.arm.name}] model ="
                f" {named!r} names a provider, and {type(self).__name__} runs"
                " only Copilot's own models, by the names Copilot's API takes"
            )
        self._copilot_token = self.settings.env.get(self.TOKEN, "")
        if not self._copilot_token:
            raise ConfigError(
                f"{self.settings.path.parent / '.env'} sets no {self.TOKEN}, which"
                f" {type(self).__name__} gives Pi"
            )

    def _extension(self) -> str:
        return f"{self.sandbox_logs.rstrip('/')}/{self.EXTENSION_NAME}"

    async def install(self, environment: BaseEnvironment) -> None:
        await super().install(environment)
        await sandbox.upload_bytes(
            environment, EXTENSION.format(host=self.ALLOWED_HOSTS[0]).encode(), self._extension()
        )

    def build_cli_flags(self) -> str:
        return " ".join([super().build_cli_flags(), "--extension", shlex.quote(self._extension())]).strip()

    async def exec_as_agent(self, environment, command, env=None, cwd=None, timeout_sec=None):
        """Give the command no token but the arm's, and that one only in the agent phase."""
        env = {key: value for key, value in (env or {}).items() if key not in self.TOKENS}
        if self._token is not None:
            env[self.TOKEN] = self._copilot_token
        return await super().exec_as_agent(
            environment, command, env=env or None, cwd=cwd, timeout_sec=timeout_sec
        )
