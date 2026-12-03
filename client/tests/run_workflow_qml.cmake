cmake_minimum_required(VERSION 3.21)

# Select whole functions so Qt always runs every data row. New functions join
# the fast suite unless they need timing, helper processes or a live backend.
set(timing productionWorkflowLatencyProfile ragSettingsUseVisibleRepository)
set(runtime runtimeConfigurationRealPythonHelperSavesDpapiAndMissionInputs)
# These run with their local HTTP services in scripts/ci-qt-integration.ps1.
set(backend missionSkillsFromMain realWorkbenchProjectStart realWorkbenchPlanDecision scopeExpansionFromMain)

execute_process(COMMAND "${WORKFLOW_BINARY}" -functions OUTPUT_VARIABLE functions
    COMMAND_ERROR_IS_FATAL ANY OUTPUT_STRIP_TRAILING_WHITESPACE)
string(REPLACE "\r\n" "\n" functions "${functions}")
string(REPLACE "()" "" functions "${functions}")
string(REPLACE "\n" ";" fast "${functions}")
foreach(case IN LISTS timing runtime backend)
    if(NOT case IN_LIST fast)
        message(FATAL_ERROR "Missing or multiply assigned workflow test: ${case}")
    endif()
    list(REMOVE_ITEM fast "${case}")
endforeach()

if(NOT GROUP MATCHES "^(fast|timing|runtime)$" OR "${${GROUP}}" STREQUAL "")
    message(FATAL_ERROR "Unknown or empty workflow test group: ${GROUP}")
endif()
execute_process(COMMAND "${WORKFLOW_BINARY}" ${${GROUP}} -v1 -o "-,txt"
    -o "workflow_qml_${GROUP}-results.xml,xml" COMMAND_ERROR_IS_FATAL ANY)
