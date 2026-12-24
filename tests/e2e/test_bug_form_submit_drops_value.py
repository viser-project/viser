"""E2E regression: submitting a form must not drop the last typed value.

Value updates and the form's submit/dirty messages used to share one throttled
sender that keeps only the newest pending message. Pressing Enter right after a
key replaced the pending value update, so ``on_submit`` saw a stale value.
"""

from __future__ import annotations

import threading

from playwright.sync_api import Page, expect

import viser

from .utils import find_gui_input


def test_form_submit_keeps_last_key(
    viser_server: viser.ViserServer, viser_page: Page
) -> None:
    """Enter pressed within the throttle window should submit the full text."""
    submitted: list[str] = []
    done = threading.Event()

    with viser_server.gui.add_form("Form") as form:
        length = viser_server.gui.add_text("Length", initial_value="22")

    @form.on_submit
    async def _(_: viser.GuiEvent) -> None:
        submitted.append(length.value)
        done.set()

    text_input = find_gui_input(viser_page, "Length")
    expect(text_input).to_be_visible(timeout=5_000)

    for text in ("24", "35", "46"):
        done.clear()
        text_input.select_text()
        viser_page.keyboard.type(text)
        viser_page.keyboard.press("Enter")
        assert done.wait(timeout=5.0)
        expect(text_input).to_have_value(text)

    assert submitted == ["24", "35", "46"]
