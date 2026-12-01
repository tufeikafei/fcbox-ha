"""DataUpdateCoordinator for the 丰巢快递柜 integration."""

from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timedelta
from typing import Any

from aiohttp import ClientTimeout

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed

from .const import (
    APP_STATUS_API_URL,
    API_BODY,
    API_URL,
    CONF_AUTHORIZATION,
    CONF_DINGTALK_TARGET,
    CONF_FC_USER_AUTH,
    CONF_FC_USER_FLAG,
    CONF_TODO_ENTITY,
    CONF_XIAOMI_NOTIFY_ENTITIES,
    DEFAULT_XIAOMI_NOTIFY_ENTITIES,
    DOMAIN,
    STATUS_MAX_PAGES,
    STATUS_PAGE_SIZE,
    UPDATE_INTERVAL_MINUTES,
    USER_AGENT,
)

_LOGGER = logging.getLogger(__name__)


class FcboxCoordinator(DataUpdateCoordinator[dict[str, Any]]):
    """Fetch pending-pickup parcels from the 丰巢 consumer API."""

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry) -> None:
        """Initialise the coordinator."""
        self._fc_user_flag: str = entry.data[CONF_FC_USER_FLAG]
        self._fc_user_auth: str = entry.data[CONF_FC_USER_AUTH]
        self._authorization: str = entry.data[CONF_AUTHORIZATION]
        self._todo_entity_id: str = str(
            entry.options.get(
                CONF_TODO_ENTITY, entry.data.get(CONF_TODO_ENTITY, "")
            )
            or ""
        ).strip()
        # On startup, poll quickly until the first To-Do scan confirms whether
        # there are outstanding parcel tasks. This also survives a temporarily
        # unavailable status-history API without delaying completion detection.
        self._has_active_todo = bool(self._todo_entity_id)
        self._dingtalk_target: str = str(
            entry.options.get(CONF_DINGTALK_TARGET, "") or ""
        ).strip()
        configured_xiaomi_targets = entry.options.get(
            CONF_XIAOMI_NOTIFY_ENTITIES, DEFAULT_XIAOMI_NOTIFY_ENTITIES
        )
        self._xiaomi_notify_entities = [
            str(entity_id).strip()
            for entity_id in configured_xiaomi_targets
            if str(entity_id).strip()
        ]
        super().__init__(
            hass,
            _LOGGER,
            name=DOMAIN,
            update_interval=timedelta(minutes=UPDATE_INTERVAL_MINUTES),
        )

    async def _async_update_data(self) -> dict[str, Any]:
        """Fetch the pending pickup list."""
        session = async_get_clientsession(self.hass)
        headers = {
            "FC_USER_FLAG": self._fc_user_flag,
            "FC_USER_AUTH": self._fc_user_auth,
            "Authorization": self._authorization,
            "User-Agent": USER_AGENT,
            "Content-Type": "application/x-www-form-urlencoded",
        }
        try:
            async with asyncio.timeout(30):
                resp = await session.post(
                    API_URL,
                    headers=headers,
                    data=API_BODY,
                    timeout=ClientTimeout(total=30),
                )
                if resp.status != 200:
                    raise UpdateFailed(f"HTTP {resp.status}")
                payload = await resp.json(content_type=None)
        except asyncio.TimeoutError as err:
            raise UpdateFailed("timeout") from err
        except Exception as err:  # noqa: BLE001
            raise UpdateFailed(str(err)) from err

        if not payload.get("success") and payload.get("code") not in ("030100000",):
            raise UpdateFailed(f"API error: {payload.get('msg')}")

        inner = payload.get("data") or {}
        result = {
            "to_pick_total": inner.get("toPickTotal") or 0,
            "items": inner.get("data") or [],
        }
        try:
            has_pending = bool(result["items"]) or int(result["to_pick_total"]) > 0
        except (TypeError, ValueError):
            has_pending = bool(result["items"])
        if self._todo_entity_id:
            status_items: list[dict[str, Any]] = []
            status_history_available = True
            try:
                status_items = await self._async_get_status_items(session)
            except Exception as err:  # noqa: BLE001
                status_history_available = False
                _LOGGER.warning(
                    "丰巢状态查询失败；本轮跳过基于状态的待办同步: %s",
                    err,
                )
            if status_history_available:
                status_counts: dict[str, int] = {}
                for status_item in status_items:
                    status = str(status_item.get("boxStatusDesc") or "<空>").strip()
                    status_counts[status] = status_counts.get(status, 0) + 1
                _LOGGER.info(
                    "丰巢状态查询已完成：返回 %d 条记录，状态分布=%s",
                    len(status_items),
                    status_counts,
                )
            if status_history_available:
                await self._async_sync_todo(status_items)
        self.update_interval = timedelta(
            minutes=5 if has_pending or self._has_active_todo else UPDATE_INTERVAL_MINUTES
        )
        return result

    async def _async_get_status_items(self, session) -> list[dict[str, Any]]:
        """Read parcel status history with the App auth already configured in HA."""
        items: list[dict[str, Any]] = []
        for page_no in range(1, STATUS_MAX_PAGES + 1):
            async with session.post(
                APP_STATUS_API_URL,
                headers={
                    "FC_USER_FLAG": self._fc_user_flag,
                    "FC_USER_AUTH": self._fc_user_auth,
                    "Authorization": self._authorization,
                    "User-Agent": USER_AGENT,
                    "Content-Type": "application/x-www-form-urlencoded",
                },
                data={
                    "pageNo": str(page_no),
                    "pageSize": str(STATUS_PAGE_SIZE),
                    "expressId": "",
                    "expressStatus": "0",
                },
                timeout=ClientTimeout(total=30),
            ) as response:
                if response.status != 200:
                    raise UpdateFailed(f"status list HTTP {response.status}")
                payload = await response.json(content_type=None)

            if not payload.get("success") and payload.get("code") not in (
                "030100000",
                30100000,
            ):
                raise UpdateFailed(f"status list API error: {payload.get('msg')}")
            data = payload.get("data") or {}
            page_items = data.get("data", []) if isinstance(data, dict) else []
            if not isinstance(page_items, list):
                break
            items.extend(item for item in page_items if isinstance(item, dict))
            if len(page_items) < STATUS_PAGE_SIZE:
                break
        return items

    async def _async_sync_todo(
        self,
        status_items: list[dict[str, Any]],
    ) -> None:
        """Sync To-Do items using the same status rules as the Node-RED flow."""
        todo_entity_id = self._todo_entity_id
        if (
            not self.hass.services.has_service("todo", "get_items")
            or self.hass.states.get(todo_entity_id) is None
        ):
            _LOGGER.debug("To-Do entity %s not ready; skipping parcel sync", todo_entity_id)
            return

        try:
            response = await self.hass.services.async_call(
                "todo",
                "get_items",
                {"status": ["needs_action", "completed"]},
                target={"entity_id": todo_entity_id},
                blocking=True,
                return_response=True,
            )
        except Exception as err:  # noqa: BLE001
            _LOGGER.warning("获取待办列表 %s 失败: %s", todo_entity_id, err)
            return

        existing_items = (response or {}).get(todo_entity_id, {}).get("items", [])
        existing_by_summary = {
            str(item.get("summary", "")).strip(): item
            for item in existing_items
            if item.get("summary")
        }
        active_codes = {
            summary.removeprefix("丰巢 ").strip()
            for summary, todo_item in existing_by_summary.items()
            if summary.startswith("丰巢 ") and todo_item.get("status") == "needs_action"
        }
        parcels_by_code: dict[str, tuple[str, dict[str, Any]]] = {}
        for item in status_items:
            code = str(item.get("code") or "").strip()
            if not code:
                continue
            status = str(item.get("boxStatusDesc") or "").strip()
            if status == "已完成":
                # A terminal record wins if the same code appears more than once.
                parcels_by_code[code] = (status, item)
            elif status == "待取件" and code not in parcels_by_code:
                parcels_by_code[code] = (status, item)

        for code, (status, item) in parcels_by_code.items():
            summary = f"丰巢 {code}"
            matched = existing_by_summary.get(summary)
            if status == "已完成":
                if matched is None or matched.get("status") == "completed":
                    continue
                try:
                    await self.hass.services.async_call(
                        "todo",
                        "update_item",
                        {"item": matched.get("uid") or summary, "status": "completed"},
                        target={"entity_id": todo_entity_id},
                        blocking=True,
                    )
                    active_codes.discard(code)
                    _LOGGER.info("已标记丰巢待办完成: %s", summary)
                except Exception as err:  # noqa: BLE001
                    _LOGGER.warning("标记丰巢待办 %s 完成失败: %s", summary, err)
                continue

            if status != "待取件":
                # Unknown/empty states are not proof that a parcel was collected.
                continue

            send_time = str(item.get("sendTm") or "")
            due_date = send_time[:10] if len(send_time) >= 10 else ""
            description = (
                f"{item.get('boxLocation') or ''} "
                f"[{item.get('companyName') or ''}] {item.get('address') or ''}"
            ).strip()
            service_data: dict[str, Any] = {
                "item": (matched.get("uid") or summary) if matched else summary,
                "description": description,
            }
            if due_date:
                service_data["due_date"] = due_date
            if matched is not None and matched.get("status") != "needs_action":
                service_data["status"] = "needs_action"
            try:
                should_notify = matched is None or matched.get("status") != "needs_action"
                if matched is None:
                    await self.hass.services.async_call(
                        "todo", "add_item", service_data,
                        target={"entity_id": todo_entity_id}, blocking=True,
                    )
                    active_codes.add(code)
                    _LOGGER.info("已添加丰巢待办: %s", summary)
                elif (
                    str(matched.get("description") or "").strip() != description
                    or (due_date and str(matched.get("due") or "")[:10] != due_date)
                    or matched.get("status") != "needs_action"
                ):
                    await self.hass.services.async_call(
                        "todo", "update_item", service_data,
                        target={"entity_id": todo_entity_id}, blocking=True,
                    )
                    active_codes.add(code)
                    _LOGGER.info("已更新丰巢待办: %s", summary)
                if should_notify:
                    await self._async_notify_new_parcel(item)
            except Exception as err:  # noqa: BLE001
                _LOGGER.warning("同步丰巢待办 %s 失败: %s", summary, err)
        self._has_active_todo = bool(active_codes)

    async def _async_notify_new_parcel(self, item: dict[str, Any]) -> None:
        """Notify DingTalk and configured XiaoAi speakers for a newly pending parcel."""
        code = str(item.get("code") or "").strip()
        company = str(item.get("companyName") or "快递").strip()
        address = str(item.get("address") or "").strip()
        box_location = str(item.get("boxLocation") or "").strip()
        message = f"收到新的丰巢快递，{company}，取件码 {code}。{box_location} {address}".strip()

        if self.hass.services.has_service("notify", "dingtalk"):
            dingtalk_data: dict[str, str] = {
                "title": "丰巢有新快递",
                "message": message,
            }
            if self._dingtalk_target:
                dingtalk_data["target"] = self._dingtalk_target
            try:
                await self.hass.services.async_call(
                    "notify", "dingtalk", dingtalk_data, blocking=True
                )
            except Exception as err:  # noqa: BLE001
                _LOGGER.warning("发送丰巢钉钉通知失败: %s", err)
        else:
            _LOGGER.debug("notify.dingtalk 不可用，跳过丰巢钉钉通知")

        for entity_id in self._xiaomi_notify_entities:
            if self.hass.states.get(entity_id) is None:
                _LOGGER.debug("小爱通知实体 %s 不可用，跳过播报", entity_id)
                continue
            try:
                await self.hass.services.async_call(
                    "notify",
                    "send_message",
                    {"message": message},
                    target={"entity_id": entity_id},
                    blocking=True,
                )
            except Exception as err:  # noqa: BLE001
                _LOGGER.warning("发送丰巢小爱播报到 %s 失败: %s", entity_id, err)

    async def async_send_daily_reminder(self, now: datetime) -> None:
        """Send a grouped reminder for all parcels still waiting for pickup."""
        del now  # The listener only needs the time as a trigger.
        items = (self.data or {}).get("items", [])
        if not isinstance(items, list):
            return
        pending_items = [
            item for item in items
            if isinstance(item, dict) and str(item.get("code") or "").strip()
        ]
        if not pending_items:
            _LOGGER.debug("没有丰巢未取件，跳过定时提醒")
            return

        groups: dict[str, list[dict[str, Any]]] = {}
        for item in pending_items:
            locker = str(item.get("boxLocation") or "").strip()
            address = str(item.get("address") or "").strip()
            group_name = address or locker or "未提供快递柜位置"
            groups.setdefault(group_name, []).append(item)

        message_lines = [
            f"丰巢未取件提醒，共 {len(pending_items)} 件，分布在 {len(groups)} 个快递柜位置。"
        ]
        for group_name, parcels in groups.items():
            message_lines.append(f"{group_name}：")
            for item in parcels:
                company = str(item.get("companyName") or "快递").strip()
                code = str(item.get("code") or "").strip()
                address = str(item.get("address") or "").strip()
                details = f"{company}，取件码 {code}"
                locker = str(item.get("boxLocation") or "").strip()
                if locker and locker != group_name:
                    details += f"，{locker}"
                if address and address != group_name:
                    details += f"，{address}"
                message_lines.append(details)
        message = "；".join(message_lines)

        if self.hass.services.has_service("notify", "dingtalk"):
            dingtalk_data: dict[str, str] = {
                "title": "丰巢未取件提醒",
                "message": message,
            }
            if self._dingtalk_target:
                dingtalk_data["target"] = self._dingtalk_target
            try:
                await self.hass.services.async_call(
                    "notify", "dingtalk", dingtalk_data, blocking=True
                )
            except Exception as err:  # noqa: BLE001
                _LOGGER.warning("发送丰巢定时钉钉提醒失败: %s", err)
        else:
            _LOGGER.debug("notify.dingtalk 不可用，跳过丰巢定时钉钉提醒")

        for entity_id in self._xiaomi_notify_entities:
            if self.hass.states.get(entity_id) is None:
                _LOGGER.debug("小爱通知实体 %s 不可用，跳过定时播报", entity_id)
                continue
            await self._async_raise_xiaomi_volume_if_needed(entity_id)
            try:
                await self.hass.services.async_call(
                    "notify",
                    "send_message",
                    {"message": message},
                    target={"entity_id": entity_id},
                    blocking=True,
                )
            except Exception as err:  # noqa: BLE001
                _LOGGER.warning("发送丰巢定时小爱播报到 %s 失败: %s", entity_id, err)

    async def _async_raise_xiaomi_volume_if_needed(self, notify_entity_id: str) -> None:
        """Raise the paired speaker to 35% before a scheduled announcement."""
        suffix = "_play_text"
        if not notify_entity_id.startswith("notify.") or suffix not in notify_entity_id:
            _LOGGER.debug("无法从小爱通知实体推导音量实体: %s", notify_entity_id)
            return
        media_player = "media_player." + notify_entity_id.removeprefix("notify.").split(
            suffix, 1
        )[0]
        state = self.hass.states.get(media_player)
        if state is None or state.state in ("unknown", "unavailable"):
            _LOGGER.debug("小爱音量实体 %s 不可用，跳过音量调整", media_player)
            return
        try:
            current_volume = float(state.attributes.get("volume_level"))
        except (TypeError, ValueError):
            _LOGGER.debug("小爱实体 %s 没有可读取的音量", media_player)
            return
        if current_volume >= 0.35:
            return
        try:
            await self.hass.services.async_call(
                "media_player",
                "volume_set",
                {"volume_level": 0.35},
                target={"entity_id": media_player},
                blocking=True,
            )
            _LOGGER.info("丰巢定时播报前将 %s 音量调至 35%%", media_player)
        except Exception as err:  # noqa: BLE001
            _LOGGER.warning("调高小爱音量 %s 失败: %s", media_player, err)

