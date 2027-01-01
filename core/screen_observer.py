"""Safe screen metadata and screenshot observation for JARVIS."""

from dataclasses import dataclass, replace
from datetime import datetime, timezone
from enum import Enum
import ctypes
import json
import os
from uuid import uuid4

from core.computer_control import ComputerController
from core.jarvis_test_resources import OwnedResourceRegistry, OwnershipState
from core.runtime_task import ActiveTaskController
from core.working_memory import EnvironmentFingerprint, WorkingMemory


class ObservationStatus(str, Enum):
    SUCCESS = "success"
    PARTIAL = "partial"
    FAILED = "failed"


@dataclass(frozen=True)
class ActiveWindow:
    title: str | None = None
    application: str | None = None
    process_id: int | None = None
    window_handle: int | None = None


@dataclass(frozen=True)
class ScreenObservation:
    timestamp: str
    screenshot_path: str | None
    screen_width: int | None
    screen_height: int | None
    active_window_title: str | None
    active_application: str | None
    status: ObservationStatus
    error: str | None = None
    observation_id: str = ""
    task_id: str | None = None
    plan_id: str | None = None
    step_id: int | None = None
    attempt_id: str | None = None
    resource_id: str | None = None
    active_process_id: int | None = None
    uia_text_state: str | None = None
    application_identity_observed: bool = False
    window_handle: int | None = None
    application: str | None = None
    freshness: str = "current"
    observed_at: str | None = None
    visible_text: str | None = None
    text_typed_observed: bool = False
    delivery_confirmed: bool = False

    @property
    def observation_status(self) -> str:
        return (
            "ok"
            if self.status is ObservationStatus.SUCCESS
            else "degraded"
        )

    @property
    def active_process(self) -> str | None:
        return self.active_application

    @property
    def active_window(self) -> str | None:
        return self.active_window_title

    @property
    def window_text(self) -> str | None:
        """Return bounded UIA text exposed from the active window."""
        return self.visible_text or self.uia_text_state

    @property
    def environment_fingerprint(self) -> EnvironmentFingerprint:
        return EnvironmentFingerprint(
            self.active_application,
            self.active_application,
            self.active_window_title,
            self.screen_width,
            self.screen_height,
        )


class ScreenObserver:
    """Capture screen state without interpreting or transmitting its contents."""

    def __init__(
        self,
        controller: ComputerController | None = None,
        working_memory: WorkingMemory | None = None,
        memory: WorkingMemory | None = None,
    ):
        self.controller = controller or ComputerController()
        self.working_memory = working_memory or memory

    def capture_screen(self) -> str:
        return self.controller.screenshot()

    def get_screen_dimensions(self) -> tuple[int | None, int | None]:
        try:
            import pyautogui
            size = pyautogui.size()
            return int(size.width), int(size.height)
        except Exception:
            return None, None

    def get_active_window(self) -> ActiveWindow:
        if os.name != "nt":
            return ActiveWindow()
        user32 = ctypes.windll.user32
        hwnd = user32.GetForegroundWindow()
        if not hwnd:
            return ActiveWindow()
        title_buffer = ctypes.create_unicode_buffer(512)
        user32.GetWindowTextW(hwnd, title_buffer, len(title_buffer))
        title = title_buffer.value or None
        process_name = None
        process_id = ctypes.c_ulong()
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(process_id))
        active_process_id = int(process_id.value) if process_id.value else None
        if process_id.value:
            try:
                import psutil
                process_name = psutil.Process(process_id.value).name()
            except Exception:
                process_name = None
        return ActiveWindow(
            title=title,
            application=process_name,
            process_id=active_process_id,
            window_handle=int(hwnd),
        )

    def _confirmed_application_identity(
        self,
        active_window: ActiveWindow,
    ) -> tuple[str | None, bool]:
        application = active_window.application
        process_name = str(application or "").casefold().replace("\\", "/")
        process_name = process_name.rsplit("/", 1)[-1].removesuffix(".exe")
        window_handle = active_window.window_handle
        process_id = active_window.process_id
        has_window_identity = (
            isinstance(window_handle, int)
            and not isinstance(window_handle, bool)
            and window_handle > 0
        )
        has_process_identity = (
            isinstance(process_id, int)
            and not isinstance(process_id, bool)
            and process_id > 0
        )
        if (
            process_name in {"notepad", "windowsnotepad", "microsoft.windowsnotepad"}
            and (has_window_identity or has_process_identity)
        ):
            return "notepad", True
        if (
            process_name == "applicationframehost"
            and "notepad" in str(active_window.title or "").casefold()
            and (has_window_identity or has_process_identity)
        ):
            return "notepad", True

        controller = self.controller
        known_application = (
            getattr(controller, "last_launched_application", None)
            or getattr(controller, "_last_focused_application", None)
        )
        if not isinstance(known_application, str) or not known_application.strip():
            return application, False
        known_application = known_application.strip().casefold()
        known_process_id = (
            getattr(controller, "last_launched_process_id", None)
            if getattr(controller, "last_launched_application", None)
            else getattr(controller, "_last_focused_process_id", None)
        )
        known_window_handle = (
            getattr(controller, "last_launched_window_handle", None)
            if getattr(controller, "last_launched_application", None)
            else getattr(controller, "_last_focused_window_handle", None)
        )
        matches_known_process = (
            has_process_identity
            and isinstance(known_process_id, int)
            and not isinstance(known_process_id, bool)
            and process_id == known_process_id
        )
        matches_known_window = (
            has_window_identity
            and isinstance(known_window_handle, int)
            and not isinstance(known_window_handle, bool)
            and window_handle == known_window_handle
        )
        if matches_known_process or matches_known_window:
            return known_application, True
        return application, False

    def observe(
        self,
        *,
        task_id: str | None = None,
        plan_id: str | None = None,
        step_id: int | None = None,
        attempt_id: str | None = None,
        resource_id: str | None = None,
        screenshot_path: str | None = None,
        capture_screenshot: bool = True,
    ) -> ScreenObservation:
        errors: list[str] = []
        if capture_screenshot and screenshot_path is None:
            try:
                screenshot_path = self.capture_screen()
            except Exception as exc:
                errors.append(f"screenshot capture failed: {type(exc).__name__}")
        try:
            width, height = self.get_screen_dimensions()
            if width is None or height is None:
                errors.append("screen dimensions unavailable")
        except Exception as exc:
            width, height = None, None
            errors.append(f"screen dimensions unavailable: {type(exc).__name__}")
        try:
            active_window = self.get_active_window()
            if not isinstance(active_window, ActiveWindow):
                raise TypeError("Active-window capture returned an invalid value.")
        except Exception as exc:
            active_window = ActiveWindow()
            errors.append(
                f"active-window metadata unavailable: {type(exc).__name__}"
            )
        if not isinstance(active_window.title, str) or not active_window.title.strip():
            errors.append("Active window title is unavailable.")
        application, identity_observed = self._confirmed_application_identity(
            active_window,
        )
        uia_text_state = None
        if active_window.window_handle is not None:
            try:
                uia_reader = getattr(self.controller, "read_uia_text_state")
                uia_text_state, partial = uia_reader(active_window.window_handle)
                if not isinstance(uia_text_state, str):
                    uia_text_state = None
                    partial = True
                if partial:
                    errors.append("UIA text observation was partial.")
            except Exception as exc:
                errors.append(f"UIA text observation failed: {type(exc).__name__}")
        if capture_screenshot and screenshot_path is None and not errors:
            errors.append("Screenshot capture returned no path.")
        status = ObservationStatus.SUCCESS if not errors else ObservationStatus.PARTIAL
        timestamp = datetime.now(timezone.utc).isoformat()
        observation = ScreenObservation(
            timestamp,
            screenshot_path,
            width,
            height,
            active_window.title,
            active_window.application,
            status,
            "; ".join(errors) if errors else None,
            str(uuid4()),
            task_id,
            plan_id,
            step_id,
            attempt_id,
            resource_id,
            active_window.process_id,
            uia_text_state,
            identity_observed,
            active_window.window_handle,
            application,
            "current",
            timestamp,
            uia_text_state,
        )
        if self.working_memory is not None:
            try:
                self.working_memory.update_observation(observation)
            except Exception as exc:
                observation = replace(
                    observation,
                    status=ObservationStatus.PARTIAL,
                    error=(
                        f"{observation.error}; " if observation.error else ""
                    ) + f"working-memory update failed: {type(exc).__name__}",
                )
        return observation

    def find_window_for_process(self, process_id: int) -> ActiveWindow | None:
        if os.name != "nt":
            return None
        user32 = ctypes.windll.user32
        matches: list[ActiveWindow] = []

        @ctypes.WINFUNCTYPE(ctypes.c_bool, ctypes.c_void_p, ctypes.c_long)
        def callback(hwnd, _lparam):
            if not user32.IsWindowVisible(hwnd):
                return True
            process_id_out = ctypes.c_ulong()
            user32.GetWindowThreadProcessId(hwnd, ctypes.byref(process_id_out))
            if int(process_id_out.value) != process_id:
                return True
            title_buffer = ctypes.create_unicode_buffer(512)
            user32.GetWindowTextW(hwnd, title_buffer, len(title_buffer))
            try:
                import psutil
                process_name = psutil.Process(process_id).name()
            except Exception:
                process_name = None
            matches.append(
                ActiveWindow(
                    title=title_buffer.value or None,
                    application=process_name,
                    process_id=int(process_id_out.value),
                    window_handle=int(hwnd),
                )
            )
            return False

        user32.EnumWindows(callback, 0)
        return matches[0] if matches else None

    def observe_application_readiness(
        self,
        expected_application: str,
        *,
        task_id: str | None = None,
        plan_id: str | None = None,
        step_id: int | None = None,
        attempt_id: str | None = None,
        resource_id: str | None = None,
        process_id: int | None = None,
    ) -> ScreenObservation:
        """Observe the actual launched process window without accepting stale foreground state."""
        errors: list[str] = []
        try:
            if process_id is not None:
                active_window = self.find_window_for_process(process_id)
                if active_window is None:
                    raise FileNotFoundError(f"No window found for process {process_id}.")
            else:
                active_window = self.get_active_window()
        except Exception as exc:
            active_window = ActiveWindow()
            errors.append(f"active-window metadata unavailable: {exc}")
        application = (active_window.application or "").casefold()
        title = (active_window.title or "").casefold()
        expected = expected_application.strip().casefold()
        if expected == "character map":
            expected = "charmap"
        application_name = application.replace("\\", "/").rsplit("/", 1)[-1]
        application_name = application_name.removesuffix(".exe")
        matches = (
            expected == "notepad"
            and "notepad" in title
            and application in {"notepad.exe", "applicationframehost.exe"}
        ) or application_name == expected
        if process_id is not None and active_window.process_id != process_id:
            matches = False
        launched_application = str(
            getattr(self.controller, "last_launched_application", "") or ""
        ).casefold()
        if launched_application == "character map":
            launched_application = "charmap"
        if (
            matches
            and process_id is not None
            and active_window.window_handle is not None
            and getattr(self.controller, "last_launched_process_id", None)
            == process_id
            and launched_application == expected
        ):
            self.controller.last_launched_window_handle = (
                active_window.window_handle
            )
        status = ObservationStatus.SUCCESS if matches and not errors else ObservationStatus.FAILED
        timestamp = datetime.now(timezone.utc).isoformat()
        observation = ScreenObservation(
            timestamp,
            None,
            None,
            None,
            active_window.title,
            active_window.application,
            status,
            "; ".join(errors) if errors else (None if matches else "Expected application is not active for the launched process."),
            str(uuid4()),
            task_id,
            plan_id,
            step_id,
            attempt_id,
            resource_id,
            active_window.process_id,
            None,
            bool(
                matches
                and (
                    isinstance(active_window.window_handle, int)
                    and active_window.window_handle > 0
                    or isinstance(active_window.process_id, int)
                    and active_window.process_id > 0
                )
            ),
            active_window.window_handle,
            expected_application.strip().casefold() if matches else None,
            "current",
            timestamp,
        )
        if self.working_memory is not None:
            self.working_memory.update_observation(observation)
        return observation


@dataclass(frozen=True)
class OwnedScreenObservationRequest:
    task_id: str
    plan_id: str
    step_id: int
    attempt_id: str
    resource_id: str

    def validate(self) -> None:
        if any(
            not isinstance(value, str) or not value.strip() or len(value) > 160
            for value in (self.task_id, self.plan_id, self.attempt_id)
        ):
            raise ValueError("Complete active screen observation identity is required.")
        if (
            isinstance(self.step_id, bool)
            or not isinstance(self.step_id, int)
            or self.step_id < 1
        ):
            raise ValueError("A valid active screen observation step is required.")
        if (
            not isinstance(self.resource_id, str)
            or not self.resource_id.strip()
            or len(self.resource_id) > 256
        ):
            raise ValueError("An owned computer resource ID is required.")


class OwnedScreenObservationError(ValueError):
    """A fail-closed screen contract rejection with bounded diagnostic fields."""

    FAILURE_CODES = frozenset({
        "resource_not_found",
        "resource_not_owned",
        "active_identity_mismatch",
        "process_exited",
        "process_access_denied",
        "process_zombie",
        "process_identity_unavailable",
        "process_identity_mismatch",
        "screen_observation_not_granted",
        "stale_observation",
        "unknown",
    })
    FAILURE_STAGES = frozenset({
        "request_validation",
        "identity_validation",
        "resource_validation",
        "process_identity",
        "observation_validation",
    })
    IDENTITY_DIMENSIONS = frozenset({
        "task_id_mismatch",
        "plan_id_mismatch",
        "step_id_mismatch",
        "attempt_id_mismatch",
        "active_identity_missing",
    })

    def __init__(
        self,
        failure_code: str,
        failure_stage: str,
        message: str,
        *,
        identity_dimension: str | None = None,
        resource_task_matches: bool | None = None,
        resource_plan_matches: bool | None = None,
        process_identity_status: str | None = None,
    ) -> None:
        self.failure_code = (
            failure_code if failure_code in self.FAILURE_CODES else "unknown"
        )
        self.failure_stage = (
            failure_stage if failure_stage in self.FAILURE_STAGES else "unknown"
        )
        self.identity_dimension = (
            identity_dimension if identity_dimension in self.IDENTITY_DIMENSIONS
            else None
        )
        self.resource_task_matches = (
            resource_task_matches
            if isinstance(resource_task_matches, bool) else None
        )
        self.resource_plan_matches = (
            resource_plan_matches
            if isinstance(resource_plan_matches, bool) else None
        )
        self.process_identity_status = (
            process_identity_status
            if process_identity_status in {
                "valid", "process_exited", "process_access_denied",
                "process_zombie", "process_identity_unavailable",
                "process_identity_mismatch", "resource_not_found",
                "resource_not_owned",
            }
            else None
        )
        super().__init__(message)


@dataclass(frozen=True)
class OwnedScreenObservation:
    """Metadata-only evidence from a JARVIS-owned, explicitly eligible resource."""

    observation_id: str
    task_id: str
    plan_id: str
    step_id: int
    attempt_id: str
    resource_id: str
    observed_at: str
    status: ObservationStatus
    screen_width: int | None
    screen_height: int | None
    active_window_title: str | None
    active_application: str | None
    scope: str = "full_desktop"

    def to_dict(self) -> dict[str, object]:
        result = {
            "observation_id": self.observation_id,
            "task_id": self.task_id,
            "plan_id": self.plan_id,
            "step_id": self.step_id,
            "attempt_id": self.attempt_id,
            "resource_id": self.resource_id,
            "observed_at": self.observed_at,
            "status": self.status.value,
            "screen_width": self.screen_width,
            "screen_height": self.screen_height,
            "active_window_title": self.active_window_title,
            "active_application": self.active_application,
            "scope": self.scope,
        }
        encoded = json.dumps(result, separators=(",", ":"))
        if len(encoded) > 2048:
            raise ValueError("Owned screen observation exceeds the result bound.")
        return result


class OwnedScreenObservationContract:
    """Gate the existing whole-screen capture behind active JARVIS ownership."""

    MAX_OBSERVATION_AGE_SECONDS = 30

    def __init__(
        self,
        *,
        observer: ScreenObserver,
        ownership: OwnedResourceRegistry,
        task_controller: ActiveTaskController,
        working_memory: WorkingMemory,
    ) -> None:
        self.observer = observer
        self.ownership = ownership
        self.task_controller = task_controller
        self.working_memory = working_memory

    def observe(
        self, request: OwnedScreenObservationRequest,
    ) -> OwnedScreenObservation:
        if not isinstance(request, OwnedScreenObservationRequest):
            raise OwnedScreenObservationError(
                "active_identity_mismatch", "request_validation",
                "A structured owned screen observation request is required.",
            )
        try:
            request.validate()
        except (TypeError, ValueError) as exc:
            raise OwnedScreenObservationError(
                "active_identity_mismatch", "request_validation",
                "Complete active screen observation identity is required.",
            ) from exc
        self._validate_active_identity(request)
        self._validate_owned_resource(request)
        captured = self.observer.observe(
            task_id=request.task_id,
            plan_id=request.plan_id,
            step_id=request.step_id,
            attempt_id=request.attempt_id,
            resource_id=request.resource_id,
        )
        self._validate_active_identity(request)
        self._validate_owned_resource(request)
        self._validate_captured_observation(request, captured)
        return OwnedScreenObservation(
            observation_id=captured.observation_id,
            task_id=request.task_id,
            plan_id=request.plan_id,
            step_id=request.step_id,
            attempt_id=request.attempt_id,
            resource_id=request.resource_id,
            observed_at=captured.timestamp,
            status=captured.status,
            screen_width=captured.screen_width,
            screen_height=captured.screen_height,
            active_window_title=self._bounded_text(captured.active_window_title, 200),
            active_application=self._bounded_text(captured.active_application, 120),
        )

    def _validate_active_identity(
        self, request: OwnedScreenObservationRequest,
    ) -> None:
        active = self.task_controller.get_active_task()
        task = self.working_memory.task
        identity_dimension = None
        if (
            active is None
            or not active.runtime_managed
            or active.state not in {"running", "processing"}
            or not self.working_memory.runtime_managed
            or task.task_state != "running"
        ):
            identity_dimension = "active_identity_missing"
        elif active.task_id != request.task_id or task.task_id != request.task_id:
            identity_dimension = "task_id_mismatch"
        elif active.plan_id != request.plan_id or task.plan_id != request.plan_id:
            identity_dimension = "plan_id_mismatch"
        elif (
            task.current_step_id != request.step_id
            or active.current_step_id != request.step_id
        ):
            identity_dimension = "step_id_mismatch"
        elif (
            task.current_attempt_id != request.attempt_id
            or active.current_attempt_id != request.attempt_id
        ):
            identity_dimension = "attempt_id_mismatch"
        elif (
            task.current_resource_id != request.resource_id
            or active.current_resource_id != request.resource_id
        ):
            identity_dimension = "active_identity_missing"
        if identity_dimension is not None:
            resource_task_matches, resource_plan_matches, process_status = (
                self._resource_identity_diagnostics(request)
            )
            raise OwnedScreenObservationError(
                "active_identity_mismatch", "identity_validation",
                "Screen observation identity does not match the active JARVIS step.",
                identity_dimension=identity_dimension,
                resource_task_matches=resource_task_matches,
                resource_plan_matches=resource_plan_matches,
                process_identity_status=process_status,
            )

    def _resource_identity_diagnostics(
        self, request: OwnedScreenObservationRequest,
    ) -> tuple[bool | None, bool | None, str]:
        resource = self.ownership.get_resource(request.resource_id)
        if resource is None:
            return None, None, "resource_not_found"
        task_matches = resource.task_id == request.task_id
        plan_matches = resource.plan_id == request.plan_id
        if resource.state is not OwnershipState.OWNED or not (
            task_matches and plan_matches
        ):
            return task_matches, plan_matches, "resource_not_owned"
        if resource.resource_type != "screen_observation_session":
            return task_matches, plan_matches, "resource_not_owned"
        session_live = self.ownership.screen_observation_session_is_live(
            request.resource_id,
            task_id=request.task_id,
            plan_id=request.plan_id,
            step_id=request.step_id,
            attempt_id=request.attempt_id,
        )
        return (
            task_matches,
            plan_matches,
            "valid" if session_live else "resource_not_owned",
        )

    def _validate_owned_resource(
        self, request: OwnedScreenObservationRequest,
    ) -> None:
        resource = self.ownership.get_resource(request.resource_id)
        if resource is None:
            raise OwnedScreenObservationError(
                "resource_not_found", "resource_validation",
                "Computer resource is not owned by the active JARVIS task.",
            )
        if (
            resource.state is not OwnershipState.OWNED
            or not self.ownership.owns_resource(
                request.resource_id,
                task_id=request.task_id,
                plan_id=request.plan_id,
                step_id=request.step_id,
                attempt_id=request.attempt_id,
            )
        ):
            raise OwnedScreenObservationError(
                "resource_not_owned", "resource_validation",
                "Computer resource is not owned by the active JARVIS task.",
            )
        if resource.resource_type != "screen_observation_session":
            raise OwnedScreenObservationError(
                "resource_not_owned", "resource_validation",
                "Screen session is not owned by the active JARVIS step.",
            )
        if (
            not isinstance(resource.metadata, dict)
            or resource.metadata.get("screen_observation_scope") != "full_desktop"
        ):
            raise OwnedScreenObservationError(
                "screen_observation_not_granted", "resource_validation",
                "Screen session is not eligible for full-desktop observation.",
            )
        if not self.ownership.screen_observation_session_is_live(
            request.resource_id,
            task_id=request.task_id,
            plan_id=request.plan_id,
            step_id=request.step_id,
            attempt_id=request.attempt_id,
        ):
            raise OwnedScreenObservationError(
                "resource_not_owned", "resource_validation",
                "Screen observation session is no longer live.",
            )

    def _validate_captured_observation(
        self,
        request: OwnedScreenObservationRequest,
        observation: ScreenObservation,
    ) -> None:
        if not isinstance(observation, ScreenObservation):
            raise OwnedScreenObservationError(
                "stale_observation", "observation_validation",
                "Screen observer returned an invalid observation.",
            )
        if (
            observation.task_id != request.task_id
            or observation.plan_id != request.plan_id
            or observation.step_id != request.step_id
            or observation.attempt_id != request.attempt_id
            or observation.resource_id != request.resource_id
            or not isinstance(observation.observation_id, str)
            or not observation.observation_id.strip()
            or len(observation.observation_id) > 160
            or not isinstance(observation.status, ObservationStatus)
            or not isinstance(observation.timestamp, str)
            or len(observation.timestamp) > 80
        ):
            raise OwnedScreenObservationError(
                "stale_observation", "observation_validation",
                "Captured screen observation identity is stale or mismatched.",
            )
        try:
            timestamp = datetime.fromisoformat(
                observation.timestamp.replace("Z", "+00:00")
            )
            if timestamp.tzinfo is None:
                timestamp = timestamp.replace(tzinfo=timezone.utc)
            age = (datetime.now(timezone.utc) - timestamp.astimezone(timezone.utc)).total_seconds()
        except (AttributeError, TypeError, ValueError, OverflowError) as exc:
            raise OwnedScreenObservationError(
                "stale_observation", "observation_validation",
                "Captured screen observation timestamp is invalid.",
            ) from exc
        if age < 0 or age > self.MAX_OBSERVATION_AGE_SECONDS:
            raise OwnedScreenObservationError(
                "stale_observation", "observation_validation",
                "Captured screen observation is stale.",
            )
        for dimension in (observation.screen_width, observation.screen_height):
            if dimension is not None and (
                isinstance(dimension, bool)
                or not isinstance(dimension, int)
                or not 1 <= dimension <= 32768
            ):
                raise ValueError("Captured screen observation dimensions are invalid.")

    @staticmethod
    def _bounded_text(value: str | None, limit: int) -> str | None:
        return value[:limit] if isinstance(value, str) else None
