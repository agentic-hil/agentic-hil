"""Explicit child-process settings for backend launches and installation."""

from __future__ import annotations

import os
import re
from collections.abc import Mapping

_PLATFORM_ENV = frozenset({
    "PATH", "PATHEXT", "SYSTEMROOT", "SYSTEMDRIVE", "WINDIR", "COMSPEC",
    "HOME", "USERPROFILE", "HOMEDRIVE", "HOMEPATH", "USER", "LOGNAME", "USERNAME",
    "APPDATA", "LOCALAPPDATA", "PROGRAMDATA",
    "TMP", "TEMP", "TMPDIR", "LANG", "LC_ALL", "LC_CTYPE",
    "XDG_CONFIG_HOME", "XDG_CACHE_HOME", "XDG_DATA_HOME", "XDG_STATE_HOME",
})

_LIBRARY_PATH_ENV = frozenset({"LD_LIBRARY_PATH", "DYLD_LIBRARY_PATH"})
TOOLCHAIN_ENV = _LIBRARY_PATH_ENV | {
    "PROGRAMFILES", "PROGRAMFILES(X86)", "PROGRAMW6432", "OPENOCD_SCRIPTS",
}
PYTHON_INSTALL_ENV = _LIBRARY_PATH_ENV | {"PYTHONUSERBASE"}
# Configured backend executables can be Python entry points, such as pyOCD.
BACKEND_TOOLCHAIN_ENV = TOOLCHAIN_ENV | PYTHON_INSTALL_ENV

_NETWORK_INSTALL_ENV = frozenset({
    "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY",
    "SSL_CERT_FILE", "SSL_CERT_DIR", "REQUESTS_CA_BUNDLE", "CURL_CA_BUNDLE",
})
PIP_ENV = _NETWORK_INSTALL_ENV | {
    "PIP_CERT", "PIP_CLIENT_CERT", "PIP_CONFIG_FILE", "PIP_CACHE_DIR",
    "PIP_INDEX_URL", "PIP_EXTRA_INDEX_URL", "PIP_NO_INDEX", "PIP_FIND_LINKS",
    "PIP_PROXY", "PIP_KEYRING_PROVIDER", "PIP_CONSTRAINT", "PIP_BUILD_CONSTRAINT",
    "PIP_TIMEOUT", "PIP_DEFAULT_TIMEOUT", "PIP_RETRIES", "PIP_RESUME_RETRIES",
}
PIP_UPGRADE_ENV = PIP_ENV | {"PIP_USER"}
PIPX_ENV = PIP_UPGRADE_ENV | {"PIPX_HOME", "PIPX_BIN_DIR", "PIPX_DEFAULT_PYTHON"}
UV_ENV = _NETWORK_INSTALL_ENV | {
    "UV_SYSTEM_CERTS", "UV_NATIVE_TLS", "UV_CONFIG_FILE", "UV_CACHE_DIR",
    "UV_TOOL_DIR", "UV_TOOL_BIN_DIR", "UV_PYTHON", "UV_PYTHON_INSTALL_DIR",
    "UV_INDEX", "UV_DEFAULT_INDEX", "UV_INDEX_URL", "UV_EXTRA_INDEX_URL",
    "UV_NO_INDEX", "UV_FIND_LINKS", "UV_OFFLINE", "UV_KEYRING_PROVIDER",
    "UV_HTTP_TIMEOUT", "UV_HTTP_CONNECT_TIMEOUT", "UV_HTTP_RETRIES",
}
_UV_INDEX_CREDENTIAL = re.compile(r"UV_INDEX_[A-Z0-9_]+_(?:USERNAME|PASSWORD)", re.ASCII | re.IGNORECASE)

# Version verification and agent refresh also use this base environment.
UPGRADE_ENV = PYTHON_INSTALL_ENV | {"UV_CACHE_DIR", "XDG_BIN_HOME", "PYYAML_FORCE_LIBYAML"}
PLUGIN_SERVER_ENV = TOOLCHAIN_ENV | {
    "AGENTIC_HIL_CONFIG", "CLAUDE_CONFIG_DIR", "UV_CACHE_DIR", "XDG_RUNTIME_DIR",
}


def child_environment(
    settings: frozenset[str] = frozenset(), *, source: Mapping[str, str] | None = None,
    uv_index_credentials: bool = False,
) -> dict[str, str]:
    """Keep only platform variables and the named settings required by this child."""
    allowed = _PLATFORM_ENV | settings
    return {
        name: value
        for name, value in (os.environ if source is None else source).items()
        if name.upper() in allowed or (uv_index_credentials and _UV_INDEX_CREDENTIAL.fullmatch(name))
    }
