"""Command failure classification and CMake diagnostic formats shared by validation and repair."""
import re


_INFRASTRUCTURE = re.compile(
    r"command not found|not recognized as an internal|unable to find executable|"
    r"could not find.*(?:compiler|ninja|cmake|package|sdk)|no cmake_\w+_compiler|"
    r"\bsdk\b[^\n]*(?:missing|not found|not installed)|"
    r"could not load cache|ninja: error: loading|createprocess failed|"
    r"cannot find (?:the file|the compiler)|fatal error lnk1104|"
    r"fatal error c1083:.*(?:windows\.h|stdlib\.h|stddef\.h|iostream)|"
    r"no space left|disk full|not enough space|access is denied|permission denied|"
    r"path.*(?:too long|exceed.*(?:260|maximum))|msb3491|msb3101|"
    r"compiler.*(?:not found|not able)|forgepilot-worker: configured executable", re.I)

CMAKE_ERROR = re.compile(
    r"^CMake Error at (?P<file>[^\r\n]+?):(?P<line>[0-9]+)(?: \((?P<command>[^()\r\n]*)\))?:\r?\n"
    r"(?P<body>[ \t]+[^\r\n]*(?:(?:\r?\n)+[ \t]+[^\r\n]*)*)", re.M)
CMAKE_LANGUAGE_ERROR = re.compile(
    r"Parse error\b|Syntax error in cmake code\b|Unknown CMake command\b|"
    r"Flow control statements are not properly nested\b|"
    r"\w+ called with incorrect number of arguments\b", re.I)


class ValidationFailure(Exception):
    def __init__(self, category, summary):
        self.category, self.summary = category, summary


def classify_command(result, phase, *, configure_diagnostic=None):
    """Configure needs an attributed project diagnostic before it can enter Repair."""
    if result.status == "succeeded":
        return "none"
    if result.status == "cancelled":
        return "cancelled"
    if (result.status != "failed" or result.returncode in {None, 125}
            or result.returncode < 0 or result.returncode > 2_147_483_647
            or (phase == "cmake_configure" and not configure_diagnostic)
            or _INFRASTRUCTURE.search(result.stdout + "\n" + result.stderr)):
        return "infrastructure_failure"
    return "code_failure"
