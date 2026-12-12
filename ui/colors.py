import os

ANSI_CODES = {
    "black": "\033[30m",
    "red": "\033[31m",
    "green": "\033[32m",
    "yellow": "\033[33m",
    "blue": "\033[34m",
    "magenta": "\033[35m",
    "cyan": "\033[36m",
    "white": "\033[37m",
    "bright_black": "\033[90m",
    "bright_red": "\033[91m",
    "bright_green": "\033[92m",
    "bright_yellow": "\033[93m",
    "bright_blue": "\033[94m",
    "bright_magenta": "\033[95m",
    "bright_cyan": "\033[96m",
    "bright_white": "\033[97m",
}
RESET = "\033[0m"


def enable_windows_ansi() -> None:
    """Aktifkan Virtual Terminal Processing di Windows agar kode ANSI terbaca."""
    if os.name == "nt":
        os.system("")


def resolve_color(name: str, fallback_code: str) -> str:
    if not name:
        return fallback_code
    key = name.strip().lower()
    if key in ("none", "off", "reset"):
        return ""
    if key.startswith("\033["):
        return key
    return ANSI_CODES.get(key, fallback_code)


class ThemeConfig:
    def __init__(
        self,
        user_color: str = "bright_yellow",
        ai_color: str = "bright_white",
        step_color: str = "bright_cyan",
        image_color: str = "bright_green",
        enabled: bool = True,
    ) -> None:
        self.enabled = enabled
        self.user = resolve_color(user_color, ANSI_CODES["bright_yellow"]) if enabled else ""
        self.ai = resolve_color(ai_color, ANSI_CODES["bright_white"]) if enabled else ""
        self.step = resolve_color(step_color, ANSI_CODES["bright_cyan"]) if enabled else ""
        self.image = resolve_color(image_color, ANSI_CODES["bright_green"]) if enabled else ""

    def colorize(self, text: str, color_code: str) -> str:
        if not self.enabled or not color_code:
            return text
        return f"{color_code}{text}{RESET}"


def load_theme_from_env() -> ThemeConfig:
    enabled_raw = os.getenv("AGENT_COLOR_ENABLED", "true").strip().lower()
    enabled = enabled_raw not in ("0", "false", "no", "off")
    return ThemeConfig(
        user_color=os.getenv("AGENT_USER_COLOR", "bright_yellow"),
        ai_color=os.getenv("AGENT_AI_COLOR", "bright_white"),
        step_color=os.getenv("AGENT_STEP_COLOR", "bright_cyan"),
        image_color=os.getenv("AGENT_IMAGE_COLOR", "bright_green"),
        enabled=enabled,
    )


ACTIVE_THEME = load_theme_from_env()