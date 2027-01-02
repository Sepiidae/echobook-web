"""First-run setup, sign-in (with the two-factor step) and sign-out."""

from fastapi.responses import RedirectResponse
from nicegui import ui

from .. import theme
from ..api import ApiError, EchoBookApi
from ..config import Settings
from ..shell import notify_error, safe_next, session_api


def _card(title: str) -> ui.card:
    theme.apply()
    ui.page_title(f"{title} · EchoBook")
    with ui.column().classes("w-full items-center q-pa-md"):
        card = ui.card().classes("w-full").style("max-width: 420px")
    with card:
        ui.label("EchoBook").classes("text-overline")
        ui.label(title).classes("text-h5")
    return card


def _server_unreachable(title: str, exc: ApiError) -> None:
    with _card(title):
        ui.label("The EchoBook server can't be reached.")
        ui.label(exc.message).classes("text-caption")
        ui.button("Try again", on_click=lambda: ui.navigate.reload())


async def _needs_setup(api: EchoBookApi) -> bool | ApiError:
    try:
        return await api.needs_setup()
    except ApiError as exc:
        return exc


def register(settings: Settings) -> None:
    @ui.page("/setup")
    async def setup_page() -> RedirectResponse | None:
        api = session_api(settings)
        needed = await _needs_setup(api)
        if isinstance(needed, ApiError):
            _server_unreachable("Set up EchoBook", needed)
            return None
        if not needed:
            return RedirectResponse("/login")

        with _card("Set up EchoBook"):
            ui.label("Create the first administrator account for this server.")
            username = ui.input("Username").props("autocomplete=username autofocus")
            display = ui.input("Your name (optional)").props("autocomplete=name")
            email = ui.input("Email (optional)").props("type=email autocomplete=email")
            password = ui.input("Password", password=True, password_toggle_button=True).props(
                "autocomplete=new-password"
            )
            repeat = ui.input(
                "Repeat the password", password=True, password_toggle_button=True
            ).props("autocomplete=new-password")

            async def create() -> None:
                if password.value != repeat.value:
                    ui.notify("The passwords don't match", type="negative")
                    return
                button.disable()
                try:
                    await api.setup(username.value, password.value, email.value, display.value)
                    await api.login(username.value, password.value)
                except ApiError as exc:
                    notify_error(exc)
                    return
                finally:
                    button.enable()
                ui.navigate.to("/")

            button = ui.button("Create administrator", on_click=create).classes("w-full")
            repeat.on("keydown.enter", create)
        return None

    @ui.page("/login")
    async def login_page(next: str = "/") -> RedirectResponse | None:
        target = safe_next(next)
        api = session_api(settings)
        if api.signed_in:
            return RedirectResponse(target)
        needed = await _needs_setup(api)
        if isinstance(needed, ApiError):
            _server_unreachable("Sign in", needed)
            return None
        if needed:
            return RedirectResponse("/setup")

        mfa_token: dict[str, str] = {}  # kept on this server, never sent to the browser

        with _card("Sign in"):
            with ui.column().classes("w-full") as password_step:
                username = ui.input("Username or email").props("autocomplete=username autofocus")
                password = ui.input("Password", password=True, password_toggle_button=True).props(
                    "autocomplete=current-password"
                )
                sign_in = ui.button("Sign in").classes("w-full")
            with ui.column().classes("w-full") as code_step:
                ui.label(
                    "Enter the code from your authenticator app, or one of your recovery codes."
                )
                code = ui.input("Code").props('autocomplete=one-time-code inputmode="numeric"')
                with ui.row().classes("w-full justify-between"):
                    back = ui.button("Back").props("flat")
                    verify = ui.button("Verify")
            code_step.set_visibility(False)

            async def submit_password() -> None:
                sign_in.disable()
                try:
                    result = await api.login(username.value, password.value)
                except ApiError as exc:
                    notify_error(exc)
                    return
                finally:
                    sign_in.enable()
                if result.mfa_required and result.mfa_token:
                    mfa_token["value"] = result.mfa_token
                    password.value = ""
                    password_step.set_visibility(False)
                    code_step.set_visibility(True)
                    code.run_method("focus")
                else:
                    ui.navigate.to(target)

            async def submit_code() -> None:
                verify.disable()
                try:
                    await api.login_mfa(mfa_token.get("value", ""), code.value)
                except ApiError as exc:
                    notify_error(exc)
                    if exc.status == 401 and "again" in exc.detail:
                        show_password_step()  # the ticket ran out: start over
                    return
                finally:
                    verify.enable()
                ui.navigate.to(target)

            def show_password_step() -> None:
                mfa_token.clear()
                code.value = ""
                code_step.set_visibility(False)
                password_step.set_visibility(True)

            sign_in.on_click(submit_password)
            password.on("keydown.enter", submit_password)
            verify.on_click(submit_code)
            code.on("keydown.enter", submit_code)
            back.on_click(show_password_step)
        return None
