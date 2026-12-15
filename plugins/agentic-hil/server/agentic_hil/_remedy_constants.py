"""Constants shared by error remedies, reference resources and their callers."""

RESOURCE_SCHEME = "agentic-hil"
CONFIG_SHAPE_URI = f"{RESOURCE_SCHEME}://reference/config-shape"
PLATFORM_PATHS_URI = f"{RESOURCE_SCHEME}://reference/platform-paths"
TARGET_SUPPORT_URI = f"{RESOURCE_SCHEME}://reference/target-support"

# The schema validator uses this field for refusals about the whole plan.
WHOLE_PLAN_FIELD = "$"

CONFIG_STALE_ERROR = "config_stale"
CONFIG_WIDENING_ERROR = "permission_widening_denied"
PERMISSION_CHANGE_IN_OPEN_RUN = "permission_change_in_open_run"
REDACTION_UNAVAILABLE_ERROR = "redaction_unavailable"

# Unsupported mode fails before bus contact. Unconfirmed mode requires recovery.
LISTEN_ONLY_UNSUPPORTED_ERROR = "can_listen_only_unsupported"
LISTEN_ONLY_UNCONFIRMED_ERROR = "can_listen_only_unconfirmed"
LISTEN_ONLY_MODE_ERROR = "can_listen_only_mode"
CAN_INTERFACE_NOT_FOUND_ERROR = "can_interface_not_found"
CAN_INTERFACE_DOWN_ERROR = "can_interface_down"
CAN_ADAPTER_LIBRARY_MISSING_ERROR = "can_adapter_library_missing"
CAN_CHANNEL_NOT_AVAILABLE_ERROR = "can_channel_not_available"
CAN_FD_REMOTE_FRAME_ERROR = "can_fd_remote_frame_unsupported"
CAN_CLASSIC_FRAME_TOO_LARGE_ERROR = "can_classic_frame_too_large"
CAN_FD_FRAME_LENGTH_INVALID_ERROR = "can_fd_frame_length_invalid"

COM_PORT_BUSY_ERROR = "com_port_busy"
RECOVERY_PHYSICAL_CHECK_ERROR = "recovery_requires_physical_check"
AUDIT_BROKEN_SCOPE = "audit_broken"
EXCLUSIVE_PERMISSION_SCOPE = "exclusive"
FLASH_CAPTURE_SCOPE = "flash_capture"

# A running server lost the configuration it loaded.
CONFIG_RUNNING_SERVER_SCOPE = "running_server"
GDB_NOT_CONFIGURED_SCOPE = "not_configured"

# The autodetected GDB disappeared after startup.
GDB_AUTODETECTED_MISSING_SCOPE = "autodetected_missing"

# Unconfigured discovery has no backend or probe binding to scope a refusal by.
DISCOVERY_SCOPE = "discovery"
UNBOUND_DEBUGGER_SCOPE = "unbound_debugger"
UNNAMED_PROBE_SCOPE = "unnamed_probe"

# The CLI includes this step only when the validation result supplies next_step.
READ_VALIDATION_NEXT_STEP = (
    "Read `next_step` inside `validation_error` first. It names the key that is wrong and the command or the "
    "configuration field that fixes it; the steps below are the general form of the same three answers."
)

_PICOTOOL_RELEASES = "Recognized picotool releases are 2.0.0, 2.1.0, 2.1.1, 2.2.0, 2.2.0-a4, 2.3.0 and 2.3.1."
_PICOTOOL_WINDOWS_FLASH = (
    "With picotool below 2.3.0 on Windows, use reset_target mode halt to enter BOOTSEL "
    "before flashing a running RP2040."
)
