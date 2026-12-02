from __future__ import annotations

from typing import TYPE_CHECKING

from captain_hook.harness.cursor.common import CursorCommonAdapter

if TYPE_CHECKING:
    from captain_hook.util.reqenv import Provider


class CursorIdeAdapter(CursorCommonAdapter):
    provider: Provider = "cursor"
