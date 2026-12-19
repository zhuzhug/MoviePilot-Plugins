"""
媒体垃圾扫描插件

扫描媒体库中的垃圾文件：断链软链接、空目录、失败整理记录。
支持手动清理和定时扫描。
"""

import os
import traceback
import json
import shutil
import hashlib
import urllib.parse
from collections import defaultdict
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from app.core.config import settings
from app.log import logger
from app.plugins import _PluginBase
from app.schemas import NotificationType
from app.utils.http import RequestUtils

# 路径保留标记：任一层目录名命中即视为「勿删」，扫描阶段不出候选、删除阶段强制拒绝。
# 用于保种目录、用户上传区、用户自建区等不应参与清理的位置。
PATH_RESERVED_MARKERS = ("勿删", "保种", "契约", "勿动", "donotdelete", "no-delete", "keep")

# 删除方式："trash" 走回收站（可恢复），"delete" 直接删除
_DELETE_MODE_TRASH = "trash"
_DELETE_MODE_DELETE = "delete"



class MediaGarbageCleaner(_PluginBase):
    """资源清理插件（原名：媒体垃圾扫描）。"""

    plugin_name = "资源清理"
    plugin_desc = "扫描媒体库断链/硬链/重复/空目录/孤儿 strm/未整理/失败记录，并给出一一对应摘要（库内实体文件、下载库冗余副本、零字节文件、孤儿媒体目录）；支持按地址与名称保护、单次确认清理；联动 Emby 列出已看/入库久不看资源，带封面多选一键删除；监听媒体库目录删除事件（文件系统事件实时捕捉 + 每日轮询兜底），自动回溯整理记录一对一清理下载源文件、种子、刮削残留与空目录。"
    plugin_icon = "mdi-broom"
    plugin_version = "1.18.2"
    plugin_label = "媒体整理"
    plugin_author = "zhuzhug"
    plugin_config_prefix = "mediagarbagecleaner_"
    plugin_order = 99
    auth_level = 1

    # 插件状态
    _enabled = False
    _exclude_dirs: List[str] = []
    _protect_name_keywords: List[str] = []  # 按名称保护喜欢的作品（不区分大小写，| 分隔），命中名称的不扫描/不清理
    _dup_only_video: bool = True  # 重复检测默认只针对视频类（占空间资源），跳过图片等小文件
    _video_exts: set = set()  # 视频扩展名集合（来自 settings.RMT_MEDIAEXT）
    _orphan_scan_enabled: bool = False  # 孤儿 strm 扫描
    _orphan_scan_source_dirs: List[str] = []  # 源目录白名单
    _orphan_scan_keep_disks: List[str] = []  # 保留的网盘名关键词
    _untransfer_scan_enabled: bool = False  # 下载目录未整理资源扫描
    _untransfer_exclude_dirs: List[str] = []  # 未整理资源排除目录
    _untransfer_exclude_keywords: str = ""  # 未整理资源排除关键词（文件名/父目录名包含则跳过）
    _scan_library_entity: bool = False  # 媒体库实体文件扫描（非软链、直接占库空间的真文件）
    _scan_download_dup: bool = False  # 下载目录冗余扫描（媒体库已有实体副本的下载源，删源不会丢内容）
    _scan_zero_byte: bool = False  # 零字节文件扫描（空文件，下载中断或未完成的残留）
    _scan_orphan_media_dir: bool = False  # 孤儿媒体目录扫描（媒体库里只有刮削元数据、无任何视频的目录）
    _scan_emby_watched: bool = False  # Emby 观看联动扫描（已看/入库久不看资源）
    _emby_server_name: str = ""  # 要扫描的媒体服务器名称
    _emby_watched_only: bool = True  # 只看已看（False=按入库天数筛选未看）
    _emby_days_unwatched: int = 180  # 未看天数阈值（入库超过该天数未看即候选）
    _emby_include_movie: bool = True  # 包含电影
    _emby_include_tv: bool = True  # 包含剧集
    _emby_delete_item: bool = True  # 删除时同步删除 Emby 媒体库条目
    _scan_results: Dict[str, Any] = {}
    _media_files_cache: Optional[Tuple[List[str], List[str], List[str]]] = None  # 媒体文件遍历缓存
    _selected: Dict[str, str] = {}  # 已选中的项目 key -> 标识符
    _delete_item_confirmed: bool = False  # 单条删除确认令牌（一次性）
    _linked_cleanup: bool = True  # 联动删除开关：删除时同步清理刮削残留/转移记录/发送删除事件/清空目录
    _linked_source_cleanup: bool = True  # 删除媒体库文件时，按整理记录联动删除下载源文件（含同一哈希的种子文件与空目录）
    _dir_watch_enabled: bool = False  # 监听媒体库目录，文件被删除（如 Emby 里删条目）时自动联动清理源文件
    _dir_watch_use_event: bool = True  # 优先用 watchfiles 事件驱动（零轮询开销），不可用时自动退回轮询
    _dir_watch_interval: int = 1440  # 轮询补齐间隔（分钟，默认一天一次）
    _dir_watch_full: bool = False  # 首次运行是否全量比对（False=只记录基线，不清理历史遗留）
    _dir_baseline: Dict[str, List[str]] = {}  # 上次扫描的媒体库快照 {目录: [文件名...]}
    _dir_watcher: Any = None  # 事件驱动监听线程句柄
    _dir_watch_stop: Any = None  # 事件驱动停止信号
    _dir_watch_events: int = 0  # 通过事件驱动处理的删除次数（统计用）
    _last_notice: Optional[Dict[str, Any]] = None  # 最近一次删除结果提示（页面顶部可见提示条）
    _category_filter: str = ""  # 分类视图筛选（空=显示全部；b/h/d/e/f/s/u/l/r/z/o/w 只显示该分类）
    _emby_filter: Dict[str, str] = {}  # Emby 细分筛选（emby_status / emby_type / emby_path）
    _emby_search: str = ""  # Emby 已看/久不看关键词搜索（匹配标题/原始名/路径）

    def init_plugin(self, config: dict = None) -> None:
        """根据插件配置初始化运行状态。"""
        self.stop_service()
        self._enabled = False
        self._exclude_dirs = []
        self._scan_results = {}
        self._selected = {}
        self._pending_delete = None
        self._delete_item_confirmed = False
        self._last_notice = self.get_data("last_notice") or None
        self._category_filter = ""
        self._untransfer_scan_enabled = False
        self._untransfer_exclude_dirs = []
        self._untransfer_exclude_keywords = ""
        self._scan_library_entity = False
        self._scan_download_dup = False
        self._scan_zero_byte = False
        self._scan_orphan_media_dir = False
        self._scan_emby_watched = False
        self._emby_server_name = ""
        self._emby_watched_only = True
        self._emby_days_unwatched = 180
        self._emby_include_movie = True
        self._emby_include_tv = True
        self._emby_delete_item = True
        self._reserved_keywords = []
        self._delete_mode = _DELETE_MODE_DELETE
        self._orphan_scan_enabled = False
        self._orphan_scan_source_dirs = []
        self._orphan_scan_keep_disks = []
        if not config:
            return
        self._enabled = bool(config.get("enabled"))
        self._untransfer_scan_enabled = bool(config.get("untransfer_scan_enabled", False))
        # 全局排除目录：旧的「未整理资源排除目录」已合并到此项，一处配置全局生效。
        excluded = self._normalize_path_list(config.get("exclude_dirs") or [])
        for _old in self._normalize_path_list(config.get("untransfer_exclude_dirs") or []):
            if _old not in excluded:
                excluded.append(_old)
        self._exclude_dirs = excluded
        # 兼容字段：全部扫描统一走 _exclude_dirs，这里保持为空避免双重过滤
        self._untransfer_exclude_dirs = []
        self._untransfer_exclude_keywords = ""
        # 一一对应类扫描：这些分类是"信息+可删项"，用于判断下载目录与媒体库是否严格对应
        self._scan_library_entity = bool(config.get("scan_library_entity", False))
        self._scan_download_dup = bool(config.get("scan_download_dup", False))
        self._scan_zero_byte = bool(config.get("scan_zero_byte", False))
        self._scan_orphan_media_dir = bool(config.get("scan_orphan_media_dir", False))
        # Emby 观看联动扫描配置
        self._scan_emby_watched = bool(config.get("scan_emby_watched", False))
        self._emby_server_name = str(config.get("emby_server_name") or "")
        self._emby_watched_only = bool(config.get("emby_watched_only", True))
        try:
            self._emby_days_unwatched = int(config.get("emby_days_unwatched") or 180)
        except (TypeError, ValueError):
            self._emby_days_unwatched = 180
        self._emby_include_movie = bool(config.get("emby_include_movie", True))
        self._emby_include_tv = bool(config.get("emby_include_tv", True))
        self._emby_delete_item = bool(config.get("emby_delete_item", True))
        # Emby 细分筛选与关键词搜索状态（持久化，重启后保留）
        self._emby_filter = self.get_data("emby_filter") or {}
        self._emby_search = str(self.get_data("emby_search") or "")
        # 路径保留关键词：路径任一层命中即永久豁免（扫描与删除都不再触碰）
        rk_raw = config.get("reserved_keywords") or ""
        if isinstance(rk_raw, str):
            self._reserved_keywords = [k.strip().lower() for k in rk_raw.split("|") if k.strip()]
        elif isinstance(rk_raw, list):
            self._reserved_keywords = [str(k).strip().lower() for k in rk_raw if str(k).strip()]
        else:
            self._reserved_keywords = []
        self._delete_mode = _DELETE_MODE_TRASH if config.get("delete_to_trash") else _DELETE_MODE_DELETE
        # 联动删除开关：删除时是否同步清理刮削残留/转移记录/发送删除事件/清空目录
        self._linked_cleanup = bool(config.get("linked_cleanup", True))
        # 下载源联动清理：删除媒体库文件（软链/硬链/实体/Emby 条目）时，
        # 按整理记录回溯到下载目录的源文件并一并删除，避免「库清干净了、源还占着空间」。
        self._linked_source_cleanup = bool(config.get("linked_source_cleanup", True))
        # 目录监听联动：优先用文件系统事件（watchfiles/inotify）实时捕捉删除，
        # 轮询仅作为每日兜底补齐；不依赖媒体服务器配置，覆盖任何删除方式。
        self._dir_watch_enabled = bool(config.get("dir_watch_enabled", False))
        self._dir_watch_use_event = bool(config.get("dir_watch_use_event", True))
        try:
            self._dir_watch_interval = max(1, int(config.get("dir_watch_interval") or 1440))
        except (TypeError, ValueError):
            self._dir_watch_interval = 1440
        self._dir_watch_full = bool(config.get("dir_watch_full", False))
        self._dir_baseline = self.get_data("dir_baseline") or {}
        # 回收站依赖检查：缺失时删除会回退为永久删除，需在启动日志里明确告知
        if self._delete_mode == _DELETE_MODE_TRASH:
            try:
                import send2trash  # noqa: F401
            except Exception:
                self._delete_mode = _DELETE_MODE_DELETE
                logger.warning("未检测到 send2trash，回收站删除不可用，已回退为直接删除；"
                               "请执行 pip install send2trash 启用可恢复删除")
        # 全局保护名称：旧的「未整理资源排除关键词」已合并到此项，一处配置全局生效。
        # 命中名称的资源在任何分类都不会被扫描/展示/删除。
        pk_raw = config.get("protect_name_keywords") or ""
        if isinstance(pk_raw, str):
            self._protect_name_keywords = [
                k.strip().lower() for k in pk_raw.split("|") if k.strip()
            ]
        elif isinstance(pk_raw, list):
            self._protect_name_keywords = [str(k).strip().lower() for k in pk_raw if str(k).strip()]
        else:
            self._protect_name_keywords = []
        _old_kw = config.get("untransfer_exclude_keywords") or ""
        for _kw in ([k.strip().lower() for k in _old_kw.split("|") if k.strip()]
                    if isinstance(_old_kw, str) else
                    [str(k).strip().lower() for k in _old_kw if str(k).strip()]):
            if _kw and _kw not in self._protect_name_keywords:
                self._protect_name_keywords.append(_kw)
        # 重复检测范围：默认只扫视频类资源（占空间），设为 False 则覆盖所有类型
        self._dup_only_video = bool(config.get("dup_only_video", True))
        try:
            self._video_exts = {e.lower() for e in getattr(settings, "RMT_MEDIAEXT", [])}
        except Exception:
            self._video_exts = set()
        # .strm 是网盘类媒体库的实体源文件，必须始终视为有效视频。
        # 不能依赖系统视频扩展名配置是否包含它，否则纯 strm 目录会被误判成只剩刮削数据的孤儿。
        self._video_exts = set(self._video_exts or set()) | {".strm"}
        self._scan_results = self.get_data("scan_results") or {}
        # 孤儿 strm 扫描配置
        self._orphan_scan_enabled = bool(config.get("orphan_scan_enabled", False))
        self._orphan_scan_source_dirs = self._normalize_path_list(config.get("orphan_scan_source_dirs") or [])
        okd = config.get("orphan_scan_keep_disks") or []
        if isinstance(okd, str):
            okd = [p.strip() for p in okd.split("|") if p.strip()]
        self._orphan_scan_keep_disks = [p.strip() for p in okd if isinstance(p, str) and p.strip()]

        # 启动文件系统事件监听（实时捕捉媒体库删除）；失败则自动退回轮询兜底
        try:
            if self._enabled and self._dir_watch_enabled and self._dir_watch_use_event:
                if not self._dir_watch_start():
                    logger.info("[资源清理] 事件监听未启用，删除联动改由每日轮询兜底")
        except Exception as e:  # noqa: BLE001
            logger.warning(f"[资源清理] 事件监听启动异常，改由每日轮询兜底: {e}")

    def get_state(self) -> bool:
        """获取插件启用状态。"""
        return self._enabled

    @staticmethod
    def get_command() -> List[Dict[str, Any]]:
        """返回插件远程命令列表。"""
        return []

    def get_api(self) -> List[Dict[str, Any]]:
        """返回插件 API 列表。"""
        return [
            {"path": "/scan", "endpoint": self._scan_all, "methods": ["GET"], "summary": "执行全量扫描", "auth": "bear"},
            {"path": "/results", "endpoint": self._get_results, "methods": ["GET"], "summary": "获取扫描结果", "auth": "bear"},
            {"path": "/delete", "endpoint": self._delete_item, "methods": ["POST", "GET"], "summary": "删除单个垃圾项", "auth": "bear"},
            {"path": "/delete_all", "endpoint": self._delete_all, "methods": ["POST"], "summary": "删除所有垃圾项", "auth": "bear"},
            {"path": "/toggle_select", "endpoint": self._toggle_select, "methods": ["POST"], "summary": "切换选中状态", "auth": "bear"},
            {"path": "/select_clear", "endpoint": self._select_clear, "methods": ["GET"], "summary": "清空所有选中", "auth": "bear"},
            {"path": "/filter_category", "endpoint": self._filter_category, "methods": ["GET"], "summary": "切换分类视图（只看某一类/恢复全部）", "auth": "bear"},
            {"path": "/filter_emby", "endpoint": self._filter_emby, "methods": ["GET"], "summary": "切换 Emby 筛选（已看/久不看/电影/剧集/路径）", "auth": "bear"},
            {"path": "/search_emby", "endpoint": self._set_emby_search, "methods": ["GET"], "summary": "Emby 已看/久不看关键词搜索", "auth": "bear"},
            {"path": "/toggle_group", "endpoint": self._toggle_group, "methods": ["GET"], "summary": "整组勾选/取消", "auth": "bear"},
            {"path": "/select_category", "endpoint": self._select_category, "methods": ["GET"], "summary": "按分类全选/反选可见项目", "auth": "bear"},
            {"path": "/batch_delete_selected", "endpoint": self._batch_delete_selected, "methods": ["POST"], "summary": "删除已选中的项目", "auth": "bear"},
            {"path": "/request_delete", "endpoint": self._request_delete, "methods": ["GET"], "summary": "发起删除请求（可一次确认直接执行）", "auth": "bear"},
            {"path": "/advance_delete", "endpoint": self._advance_delete, "methods": ["GET"], "summary": "（已废弃，保留向后兼容）", "auth": "bear"},
            {"path": "/confirm_delete", "endpoint": self._confirm_delete, "methods": ["GET"], "summary": "（已废弃，保留向后兼容）", "auth": "bear"},
            {"path": "/cancel_delete", "endpoint": self._cancel_delete, "methods": ["GET"], "summary": "（已废弃，保留向后兼容）", "auth": "bear"},
            {"path": "/refresh", "endpoint": self._refresh, "methods": ["GET"], "summary": "刷新当前结果视图", "auth": "bear"},
            {"path": "/dir_watch_status", "endpoint": self._dir_watch_status_api, "methods": ["GET"], "summary": "查看删除联动监听状态", "auth": "bear"},
        ]

    def _dir_watch_status_api(self) -> dict:
        """返回删除联动监听状态，便于用户确认事件监听是否生效。"""
        watcher = self._dir_watcher
        return {
            "enabled": self._dir_watch_enabled,
            "use_event": self._dir_watch_use_event,
            "event_watcher_running": bool(watcher and watcher.is_alive()),
            "event_deleted_handled": self._dir_watch_events,
            "poll_interval_minutes": self._dir_watch_interval,
            "library_dirs": [d for d in self._get_library_dirs() if os.path.isdir(d)],
        }

    def get_form(self) -> Tuple[Optional[List[dict]], Dict[str, Any]]:
        """返回插件配置表单与默认配置。

        表单按「全局保护 / 扫描开关 / 媒体服务器联动」三组折叠展示：
        保护类配置各只有一处（排除目录、保护名称、保留关键词），全局生效，
        不再按扫描分类重复配置。
        """
        return [
            {
                "component": "VForm",
                "content": [
                    {"component": "VSwitch", "props": {"model": "enabled", "label": "启用插件"}},
                    {"component": "VSwitch", "props": {"model": "dup_only_video", "label": "重复检测仅限视频类（占空间资源，跳过图片/字幕等小文件）"}},
                    {"component": "VSwitch", "props": {"model": "delete_to_trash", "label": "删除走回收站（可恢复；回收站不可用时自动回退直接删除）"}},
                    {"component": "VSwitch", "props": {"model": "linked_cleanup", "label": "联动删除（关闭后只删文件本体，不同步清理刮削残留/转移记录/删除事件/空目录）"}},
                    {"component": "VSwitch", "props": {"model": "linked_source_cleanup", "label": "联动删除下载源文件（删除媒体库文件时，按整理记录一并删除下载目录的源文件与其种子，彻底释放空间）"}},
                    {"component": "VSwitch", "props": {"model": "dir_watch_enabled", "label": "监听媒体库目录删除（文件被删除时自动清理对应源文件，不依赖媒体服务器配置）"}},
                    {"component": "VSwitch", "props": {"model": "dir_watch_use_event", "label": "使用文件系统事件（实时捕捉删除，零轮询开销；关闭或系统不支持时改用轮询）"}},
                    {"component": "VTextField", "props": {"model": "dir_watch_interval", "label": "轮询兜底间隔（分钟）", "type": "number", "hint": "事件模式为主，轮询仅用于每日补齐遗漏；默认 1440 即一天一次"}},
                    {"component": "VSwitch", "props": {"model": "dir_watch_full", "label": "首次运行全量比对（关闭时只建立基线快照，不清理已存在的历史删除）"}},
                    {
                        "component": "VExpansionPanels",
                        "props": {"variant": "accordion", "class": "mt-2"},
                        "content": [
                            # ---------- 全局保护：一处配置，所有扫描生效 ----------
                            {
                                "component": "VExpansionPanel",
                                "content": [
                                    {"component": "VExpansionPanelTitle", "props": {"class": "text-subtitle-2"},
                                     "content": [{"component": "VIcon", "props": {"icon": "mdi-shield-lock-outline", "color": "success", "class": "mr-2", "size": "small"}},
                                                 {"component": "span", "text": "全局保护（一次配置，所有扫描都不碰）"}]},
                                    {"component": "VExpansionPanelText", "content": [
                                        {"component": "VCombobox", "props": {
                                            "model": "exclude_dirs",
                                            "label": "保护目录 / 排除目录（这些地址下的内容所有扫描都不包含）",
                                            "items": self._exclude_dir_options(),
                                            "multiple": True,
                                            "chips": True,
                                            "clearable": True,
                                            "deletableChips": True,
                                            "delimiters": [",", "\n"],
                                            "placeholder": "选择或输入路径，如 /media/tv/未分类/anistrm",
                                            "hint": "全局生效：断链/硬链/重复/空目录/孤儿/未整理/实体/冗余/零字节/孤儿目录/Emby 全部适用",
                                        }},
                                        {"component": "VTextField", "props": {
                                            "model": "protect_name_keywords",
                                            "label": "保护名称（作品名关键词，不区分大小写，| 分隔）",
                                            "clearable": True,
                                            "placeholder": "如: 寻梦环游记|鬼灭之刃|权力的游戏",
                                            "hint": "全局生效：命中名称的资源在所有分类都不会被扫描、展示或删除",
                                        }},
                                        {"component": "VTextField", "props": {
                                            "model": "reserved_keywords",
                                            "label": "保留关键词（| 分隔；路径任一层目录名命中即永久豁免）",
                                            "clearable": True,
                                            "placeholder": "如: 保种|契约|上传",
                                            "hint": "内置：勿删、保种、契约、勿动、donotdelete",
                                        }},
                                    ]},
                                ],
                            },
                            # ---------- 扫描开关：只保留开关，不再重复保护配置 ----------
                            {
                                "component": "VExpansionPanel",
                                "content": [
                                    {"component": "VExpansionPanelTitle", "props": {"class": "text-subtitle-2"},
                                     "content": [{"component": "VIcon", "props": {"icon": "mdi-magnify-scan", "color": "primary", "class": "mr-2", "size": "small"}},
                                                 {"component": "span", "text": "扫描开关"}]},
                                    {"component": "VExpansionPanelText", "content": [
                                        {"component": "VSwitch", "props": {"model": "orphan_scan_enabled", "label": "孤儿 strm 扫描（源目录已删除但媒体库仍有残留的 strm/nfo）"}},
                                        {"component": "VSwitch", "props": {"model": "untransfer_scan_enabled", "label": "下载目录未整理资源扫描（从未经整理的媒体文件）"}},
                                        {"component": "VSwitch", "props": {"model": "scan_library_entity", "label": "媒体库实体文件扫描（库内非软链的真文件）"}},
                                        {"component": "VSwitch", "props": {"model": "scan_download_dup", "label": "下载库冗余扫描（媒体库已有实体副本的下载源）"}},
                                        {"component": "VSwitch", "props": {"model": "scan_zero_byte", "label": "零字节文件扫描（下载中断的空文件残留）"}},
                                        {"component": "VSwitch", "props": {"model": "scan_orphan_media_dir", "label": "孤儿媒体目录扫描（只有刮削元数据、无任何视频）"}},
                                    ]},
                                ],
                            },
                            # ---------- 媒体服务器联动 ----------
                            {
                                "component": "VExpansionPanel",
                                "content": [
                                    {"component": "VExpansionPanelTitle", "props": {"class": "text-subtitle-2"},
                                     "content": [{"component": "VIcon", "props": {"icon": "mdi-eye-check-outline", "color": "purple", "class": "mr-2", "size": "small"}},
                                                 {"component": "span", "text": "媒体服务器联动（Emby 已看/久不看）"}]},
                                    {"component": "VExpansionPanelText", "content": [
                                        {"component": "VSwitch", "props": {"model": "scan_emby_watched", "label": "启用 Emby 观看联动扫描"}},
                                        {"component": "VSelect", "props": {
                                            "model": "emby_server_name",
                                            "label": "媒体服务器（Emby）",
                                            "items": self._emby_server_options(),
                                            "clearable": True,
                                            "placeholder": "选择要扫描的 Emby 服务器",
                                            "hint": "仅列出类型为 Emby 的媒体服务器",
                                        }},
                                        {"component": "VRow", "props": {"class": "mb-2"}, "content": [
                                            {"component": "VCol", "props": {"cols": 12, "md": 6}, "content": [
                                                {"component": "VSwitch", "props": {"model": "emby_watched_only", "label": "只看已看（关闭=按入库天数筛选未看）"}},
                                            ]},
                                            {"component": "VCol", "props": {"cols": 12, "md": 6}, "content": [
                                                {"component": "VTextField", "props": {
                                                    "model": "emby_days_unwatched", "label": "未看天数阈值", "type": "number",
                                                    "placeholder": "180", "hint": "入库超过该天数仍未看即列为候选",
                                                }},
                                            ]},
                                        ]},
                                        {"component": "VRow", "props": {"class": "mb-2"}, "content": [
                                            {"component": "VCol", "props": {"cols": 12, "md": 6}, "content": [
                                                {"component": "VSwitch", "props": {"model": "emby_include_movie", "label": "包含电影"}},
                                            ]},
                                            {"component": "VCol", "props": {"cols": 12, "md": 6}, "content": [
                                                {"component": "VSwitch", "props": {"model": "emby_include_tv", "label": "包含剧集"}},
                                            ]},
                                        ]},
                                        {"component": "VSwitch", "props": {"model": "emby_delete_item", "label": "删除时同步删除 Emby 媒体库条目"}},
                                    ]},
                                ],
                            },
                            # ---------- 高级：少数专用参数 ----------
                            {
                                "component": "VExpansionPanel",
                                "content": [
                                    {"component": "VExpansionPanelTitle", "props": {"class": "text-subtitle-2"},
                                     "content": [{"component": "VIcon", "props": {"icon": "mdi-cog-outline", "color": "grey", "class": "mr-2", "size": "small"}},
                                                 {"component": "span", "text": "高级（孤儿 strm 参数）"}]},
                                    {"component": "VExpansionPanelText", "content": [
                                        {"component": "VCombobox", "props": {
                                            "model": "orphan_scan_source_dirs",
                                            "label": "源目录列表（按此目录里存在的 strm 判断整理目录里哪些是孤儿）",
                                            "items": self._orphan_source_options(),
                                            "multiple": True,
                                            "chips": True,
                                            "clearable": True,
                                            "deletableChips": True,
                                            "delimiters": [",", "\n"],
                                            "placeholder": "如: /media/downloads/网盘/115网盘",
                                        }},
                                        {"component": "VTextField", "props": {
                                            "model": "orphan_scan_keep_disks",
                                            "label": "保留的网盘名关键词（白名单，| 分隔；未命中的 strm 视为孤儿）",
                                            "clearable": True,
                                            "placeholder": "如: 115网盘|夸克云盘",
                                            "hint": "留空时按源目录白名单比对；非空时优先按网盘名关键词过滤",
                                        }},
                                    ]},
                                ],
                            },
                        ],
                    },
                ],
            }
        ], {"enabled": False, "exclude_dirs": [], "dup_only_video": True, "protect_name_keywords": "",
            "orphan_scan_enabled": False, "orphan_scan_source_dirs": [], "orphan_scan_keep_disks": "",
            "untransfer_scan_enabled": False, "delete_to_trash": True, "reserved_keywords": "",
            "linked_cleanup": True, "linked_source_cleanup": True,
            "dir_watch_enabled": False, "dir_watch_use_event": True,
            "dir_watch_interval": 1440, "dir_watch_full": False,
            "scan_library_entity": False, "scan_download_dup": False,
            "scan_zero_byte": False, "scan_orphan_media_dir": False,
            "scan_emby_watched": False, "emby_server_name": "", "emby_watched_only": True,
            "emby_days_unwatched": 180, "emby_include_movie": True, "emby_include_tv": True,
            "emby_delete_item": True}

    # ==================== 目录候选（下拉选项） ====================

    @staticmethod
    def _load_dir_configs() -> List[Any]:
        """读取系统配置的下载/媒体库目录。

        优先使用 DirectoryHelper（当前版本入口），旧宿主回退到 DirectoryOper。
        """
        try:
            from app.helper.directory import DirectoryHelper
            confs = DirectoryHelper().get_dirs()
            if confs:
                return list(confs)
        except Exception:
            pass
        try:
            from app.db.directory_oper import DirectoryOper  # 旧版宿主兼容
            return list(DirectoryOper().list() or [])
        except Exception:
            return []

    @staticmethod
    def _classification_paths() -> List[str]:
        """读取分类策略中启用的媒体库分类路径（用于下拉候选）。"""
        paths: List[str] = []
        try:
            from app.db.systemconfig_oper import SystemConfigOper
            raw = SystemConfigOper().get("MediaClassificationPolicy")
            if isinstance(raw, str):
                raw = json.loads(raw)
            if isinstance(raw, dict):
                for cat in ((raw.get("active") or {}).get("categories") or []):
                    if not isinstance(cat, dict) or not cat.get("enabled", True):
                        continue
                    for p in cat.get("path") or []:
                        s = str(p).strip().rstrip("/") if p else ""
                        if s and s not in paths:
                            paths.append(s)
        except Exception:
            pass
        return paths

    @staticmethod
    def _disk_subdirs(base: str, depth: int = 1, limit: int = 200) -> List[str]:
        """列出指定目录下的子目录（限定层级与数量，用于下拉候选）。"""
        out: List[str] = []
        if not base or not os.path.isdir(base):
            return out
        base_norm = base.rstrip(os.sep)
        base_depth = base_norm.count(os.sep)
        try:
            for root, dirs, _ in os.walk(base_norm):
                cur_depth = root.rstrip(os.sep).count(os.sep) - base_depth
                if cur_depth >= depth:
                    dirs[:] = []
                    continue
                dirs[:] = sorted(
                    d for d in dirs
                    if not d.startswith(".") and d not in ("@eaDir", "#recycle")
                )
                for d in dirs:
                    out.append(os.path.join(root, d))
                    if len(out) >= limit:
                        return out
        except OSError:
            pass
        return out

    @staticmethod
    def _dedupe_paths(paths: List[str]) -> List[Dict[str, str]]:
        """去重并转换为下拉选项（保持输入顺序）。"""
        seen = set()
        opts: List[Dict[str, str]] = []
        for p in paths:
            if p is None:
                continue
            s = str(p).strip()
            if not s:
                continue
            s = s.rstrip("/") or s
            if s in seen:
                continue
            seen.add(s)
            opts.append({"title": s, "value": s})
        return opts

    def _emby_server_options(self) -> List[Dict[str, str]]:
        """构建 Emby 媒体服务器下拉候选（仅类型为 emby 的已配置服务器）。"""
        opts: List[Dict[str, str]] = []
        try:
            from app.helper.mediaserver import MediaServerHelper
            for conf in MediaServerHelper().get_configs().values():
                if str(conf.type or "").lower() != "emby":
                    continue
                name = conf.name or ""
                if name:
                    opts.append({"title": name, "value": name})
        except Exception as e:
            logger.warning(f"[资源清理] 获取 Emby 服务器列表失败: {e}")
        return opts

    def _exclude_dir_options(self) -> List[Dict[str, str]]:
        """构建排除目录下拉候选。

        来源：系统目录配置（下载/媒体库）→ 分类策略路径 → 磁盘一级子目录 →
        已扫描结果父目录 → 当前已保存值。
        """
        candidates: List[str] = []

        for d in self._load_dir_configs():
            for k in ("download_path", "library_path"):
                v = getattr(d, k, None)
                if v:
                    candidates.append(str(v))

        candidates.extend(self._classification_paths())

        for base in ("/media/tv", "/media/movie", "/media/music", "/media/downloads"):
            candidates.extend(self._disk_subdirs(base, depth=1))

        for cat in ("broken_symlinks", "hardlinks", "duplicates", "empty_dirs",
                    "orphan_streams", "untransferred"):
            for item in (self._scan_results or {}).get(cat, [])[:200]:
                p = item.get("path", "")
                if p:
                    candidates.append(os.path.dirname(p))

        candidates.extend(self._exclude_dirs or [])

        return self._dedupe_paths(candidates)

    @staticmethod
    def _detect_disk_from_strm(content: str) -> Optional[str]:
        """从 strm 内容里解析出网盘类型名。"""
        if not content:
            return None
        if ":9527" in content:
            return "115网盘"
        if "/d/" in content:
            try:
                rel = content.split("/d/", 1)[1].split("?", 1)[0]
                first_seg = urllib.parse.unquote(rel.split("/", 1)[0])
                if "115" in first_seg:
                    return "115网盘"
                if "夸克" in first_seg:
                    return "夸克云盘"
                if "迅雷" in first_seg:
                    return "迅雷云盘"
                if "百度" in first_seg or "百度云" in first_seg:
                    return "百度网盘"
                for kw in ("阿里云盘", "天翼云盘", "移动云盘", "123云盘", "城通网盘", "新浪微盘"):
                    if kw in first_seg:
                        return kw
                return first_seg
            except Exception:
                return None
        return None

    @staticmethod
    def _collect_source_dir_names(source_dirs: List[str]) -> set:
        """遍历源目录列表，收集所有 strm 父级文件夹的 basename 集合。"""
        names = set()
        for base in source_dirs:
            if not os.path.isdir(base):
                continue
            try:
                for root, dirs, files in os.walk(base):
                    for f in files:
                        if f.endswith(".strm"):
                            names.add(os.path.basename(root))
            except Exception:
                continue
        return names

    def _orphan_source_options(self) -> List[Dict[str, str]]:
        """构建源目录下拉候选：网盘源目录 + 系统下载目录 + 常见下载根 + 已保存值。"""
        candidates: List[str] = []

        cloud_root = "/media/downloads/网盘"
        if os.path.isdir(cloud_root):
            candidates.append(cloud_root)
            candidates.extend(self._disk_subdirs(cloud_root, depth=2))

        for d in self._load_dir_configs():
            dp = getattr(d, "download_path", None)
            if dp:
                root = str(dp)
                candidates.append(root)
                candidates.extend(self._disk_subdirs(root.rstrip("/") or root, depth=1))

        for extra in ("/media/downloads", "/media/downloads/BT下载", "/media/downloads/短剧",
                      "/media/downloads/Anistrm", "/media/downloads/音乐"):
            if os.path.isdir(extra):
                candidates.append(extra)

        candidates.extend(self._orphan_scan_source_dirs or [])

        return self._dedupe_paths(candidates)

    def _normalize_path_list(self, raw: Any) -> List[str]:
        """把 VCombobox 提交的 {title,value} 字典列表或纯字符串列表归一化为纯路径字符串列表。

        兼容旧版换行分隔字符串（exclude_dirs 早期用 VTextarea 存储）。
        """
        if raw is None:
            return []
        if isinstance(raw, str):
            return [d.strip() for d in raw.split("\n") if d.strip()]
        result: List[str] = []
        for item in raw if isinstance(raw, (list, tuple, set)) else []:
            if isinstance(item, str):
                if item.strip():
                    result.append(item.strip())
            elif isinstance(item, dict):
                val = item.get("value")
                if val and str(val).strip():
                    result.append(str(val).strip())
        return result

    @staticmethod
    def _stat_card(title: str, value: str, icon: str, color: str, subtitle: str,
                   filter_api: str = "", prefix: str = "", active: bool = False) -> dict:
        """紧凑统计 chip：图标 + 名称 + 数量，点击可只看该类（替代原先的大卡片）。

        比大卡片节省大量纵向空间，12 类可在一两行内排完。
        传入 filter_api 与 prefix 时成为可点击的筛选按钮；active 表示当前已选中该类。
        """
        chip_props: Dict[str, Any] = {
            "size": "small",
            "variant": "flat" if active else "tonal",
            "color": color,
            "prepend-icon": icon,
            "class": "text-none mr-1 mb-1",
        }
        node: Dict[str, Any] = {
            "component": "VBtn",
            "props": chip_props,
            "content": [
                {"component": "span", "text": title},
                {"component": "VChip", "props": {
                    "size": "x-small", "variant": "text", "color": "white", "class": "ml-2 px-1",
                }, "text": value},
            ],
        }
        if filter_api and prefix:
            node["events"] = {"click": {"api": filter_api, "method": "get",
                                        "params": {"category": prefix}}}
            # 悬停提示说明用途
            node["props"]["title"] = f"{title}：{subtitle}（点击只看该类，再点恢复全部）"
        return node

    @staticmethod
    def _action_button(text: str, icon: str, color: str, api: str, method: str = "post", disabled: bool = False) -> dict:
        """对齐 MP 运维助手 的 _action_button 风格：块级按钮 + tonal 配色。"""
        btn = {
            "component": "VBtn",
            "props": {
                "block": True,
                "variant": "tonal",
                "color": color,
                "prepend-icon": icon,
                "class": "text-none mb-2",
                "disabled": disabled,
            },
            "text": text,
            "events": {"click": {"api": api, "method": method}},
        }
        return {
            "component": "VCol",
            "props": {"cols": 6, "md": 3},
            "content": [btn],
        }

    @staticmethod
    def _section_header_btn(text: str, icon: str, api: str) -> dict:
        """分类卡片头部的紧凑动作按钮（全选/反选）。"""
        return {
            "component": "VBtn",
            "props": {
                "size": "x-small", "variant": "tonal", "color": "primary",
                "prepend-icon": icon, "class": "text-none ml-1",
            },
            "text": text,
            "events": {"click": {"api": api, "method": "get"}},
        }

    @staticmethod
    def _section_card(title: str, icon: str, color: str, count: int, rows: Optional[List[dict]],
                      header_actions: Optional[List[dict]] = None, grid: bool = False,
                      title_suffix: Optional[dict] = None,
                      right_fixed: Optional[dict] = None) -> dict:
        """带图标标题与计数 chip 的分类卡片。header_actions 为卡片标题右侧的紧凑按钮（如按分类全选/反选）。

        grid 为 True 时 rows 按 VRow/VCol 响应式网格渲染（每行多列），
        用于 Emby 观看联动等横排卡片布局，避免竖排列表浪费空间。
        title_suffix 为紧跟标题文字的组件（随标题流式排布，可被折叠省略）。
        right_fixed 为**固定在标题行最右侧**的组件（如搜索框）：标题与中间动作
        都被限制在左侧弹性区并可被省略截断，右侧组件永远不被挤到下一行。
        """
        left_parts: List[dict] = [
            {"component": "VIcon", "props": {"icon": icon, "color": color, "class": "mr-2", "size": "small"}},
            # 标题用省略号截断，保证右侧固定组件有位置
            {"component": "span", "props": {
                "class": "text-truncate",
                "style": "min-width: 0; white-space: nowrap; overflow: hidden; text-overflow: ellipsis;",
            }, "text": title},
        ]
        if title_suffix:
            left_parts.append(title_suffix)
        if header_actions:
            left_parts.extend(header_actions)
        left_parts.append(
            {"component": "VChip", "props": {"size": "small", "variant": "tonal", "color": color,
                                             "class": "ml-2 flex-shrink-0"}, "text": f"{count} 项"}
        )
        if right_fixed:
            # 左区可收缩省略，右区固定不换行
            header_content = [
                {"component": "div", "props": {
                    "class": "d-flex align-center flex-grow-1",
                    "style": "min-width: 0; overflow: hidden; flex-wrap: nowrap;",
                }, "content": left_parts},
                {"component": "div", "props": {
                    "class": "d-flex align-center flex-shrink-0 ml-2",
                    "style": "flex-wrap: nowrap;",
                }, "content": [right_fixed]},
            ]
        else:
            header_content = left_parts
        if rows:
            if grid:
                # 横排网格：每项一个 VCol（响应式 12/6/4/3 列，一行可容纳多个卡片）
                cols = []
                for r in rows:
                    cols.append({"component": "VCol", "props": {
                        "cols": 12, "sm": 6, "md": 4, "lg": 3, "xl": 3,
                    }, "content": [r]})
                body = {
                    "component": "VContainer",
                    "props": {"class": "py-2", "fluid": True},
                    "content": [{"component": "VRow", "props": {"dense": True}, "content": cols}],
                }
            else:
                body = {"component": "VList", "props": {"density": "compact", "class": "py-2"}, "content": rows}
        else:
            body = {"component": "VCardText", "props": {"class": "text-center text-caption text-medium-emphasis py-4"}, "text": "无此项"}
        return {
            "component": "VCard",
            "props": {"variant": "outlined", "class": "mb-4"},
            "content": [
                {
                    "component": "VCardTitle",
                    "props": {"class": "text-subtitle-2 d-flex align-center px-4 py-2"},
                    "content": header_content,
                },
                {"component": "VDivider"},
                body,
            ],
        }

    @staticmethod
    def _item_row(key: str, title: str, subtitle: str, is_selected: bool,
                  toggle_api: str, delete_api: str, delete_params: dict,
                  image: str = "", title_attr: str = "") -> dict:
        """圆角描边列表行，选中态强对比高亮（深浅主题均明显）。

        参考辅种查看 v0.5.13 的教训：Vuetify VBtn 的 ``variant="text"`` + 图标色相近时
        视觉存在感极弱，列表选择控件默认用 outlined/flat 才有区分度。这里选中态用
        绿色左边框 + 浅绿底 + 实心绿 checkbox + 绿字标题 四重标记。
        """
        if is_selected:
            row_class = "rounded border mb-1 px-2 bg-success-lighten-4"
            row_style = "border-left: 4px solid #66BB6A;"
            title_class = "text-caption text-success"
            title_style = "font-family: monospace; word-break: break-all;"
            checkbox_variant = "flat"
            checkbox_color = "success"
            checkbox_icon = "mdi-checkbox-marked"
        else:
            row_class = "rounded border mb-1 px-2"
            row_style = ""
            title_class = "text-caption"
            title_style = "font-family: monospace; word-break: break-all;"
            checkbox_variant = "outlined"
            checkbox_color = "grey-darken-1"
            checkbox_icon = "mdi-checkbox-blank-outline"
        checkbox = {
            "component": "VBtn",
            "props": {
                "icon": checkbox_icon,
                "size": "small",
                "variant": checkbox_variant,
                "color": checkbox_color,
                "class": "ma-0 pa-0 mr-2",
            },
            "events": {"click": {"api": toggle_api, "method": "post", "params": {"key": key}}},
        }
        title_props: Dict[str, Any] = {"class": title_class, "style": title_style}
        # 标题被中间省略时，用原生 title 属性挂完整路径，悬停即可查看
        if title_attr and title_attr != title:
            title_props["title"] = title_attr
        title_block = {
            "component": "VListItemTitle",
            "props": title_props,
            "text": title,
        }
        if subtitle:
            sub_block = {
                "component": "VListItemSubtitle",
                "props": {"class": "text-caption", "style": "color: #ff5252;"},
                "text": subtitle,
            }
        else:
            sub_block = {"component": "div", "props": {"class": "d-none"}}
        delete_btn = {
            "component": "VBtn",
            "props": {
                "size": "x-small",
                "variant": "flat",
                "color": "error",
                "density": "comfortable",
            },
            "text": "删除",
            "events": {"click": {"api": delete_api, "method": "post", "params": delete_params}},
        }
        list_props: Dict[str, Any] = {"density": "compact", "class": row_class}
        if row_style:
            list_props["style"] = row_style
        row_content = [checkbox]
        if image:
            row_content.append({
                "component": "VImg",
                "props": {"src": image, "width": 36, "height": 50, "cover": True, "class": "rounded mr-2", "style": "flex-shrink: 0;"},
            })
        row_content.extend([title_block, sub_block, {"component": "VSpacer"}, delete_btn])
        return {
            "component": "VListItem",
            "props": list_props,
            "content": row_content,
        }

    @staticmethod
    def _group_display_title(parent: str) -> str:
        """由父目录绝对路径生成可读的组标题（取末 1~2 段，避免整条长路径）。

        例如 /media/tv/日番/无职转生 (2021)/Season 3 → 「无职转生 (2021)/Season 3」
        只有一段时直接用该段；为空时回退原值。
        """
        parts = [p for p in str(parent or "").strip("/").split("/") if p]
        if not parts:
            return str(parent or "")
        if len(parts) >= 2:
            return f"{parts[-2]}/{parts[-1]}"
        return parts[-1]

    def _grouped_rows(self, items: List[Dict[str, Any]], prefix: str, selected: dict,
                      toggle_api: str, delete_api: str, path_key: str = "path",
                      title_key: str = "path", subtitle_fn=None, delete_type: str = "",
                      max_groups: int = 50, toggle_group_api: str = "") -> List[dict]:
        """按父目录分组渲染垃圾项：同目录的多个文件合并为可展开折叠面板。

        关键约定（与「全选/反选」「删除定位」强绑定的不变式）：
        子项 key 统一为 ``{prefix}:{原始下标}``，原始下标指向该分类未分组列表
        中的位置。这样渲染、`_visible_keys`、`_item_by_index` 三方使用同一套
        下标，界面勾选与最终删除的条目必然一致，不会出现"勾了没打勾"或"删错项"。

        组标题改为「作品目录名 + 父路径（中间省略）」+ 数量/体积，
        并在标题右侧提供整组勾选，解决折叠状态下看不到任何勾选控件的问题。
        """
        # 整组勾选接口：默认取 get_page 中注入的地址，调用方可显式覆盖
        toggle_group_api = toggle_group_api or getattr(self, "_toggle_group_api", "")
        # 只渲染前 100 条，与 _visible_keys 的可选范围保持一致
        limited = list(enumerate(items))[:100]
        groups: Dict[str, List[tuple]] = {}
        for flat_idx, item in limited:
            path = item.get(path_key, "")
            parent = os.path.dirname(path) or path
            groups.setdefault(parent, []).append((flat_idx, item))

        panels = []
        for parent, group_pairs in list(groups.items())[:max_groups]:
            first = group_pairs[0][1]
            count = len(group_pairs)
            child_idxs = [fi for fi, _ in group_pairs]
            all_selected = bool(child_idxs) and all(f"{prefix}:{fi}" in selected for fi in child_idxs)

            # 组标题：可读目录名 + 中间省略的父路径 + 数量/体积
            title_text = self._group_display_title(parent)
            sub_path = self._ellipsize_middle(parent, 64)
            total_size = 0
            for _, child in group_pairs:
                try:
                    total_size += int(child.get("size") or 0)
                except (TypeError, ValueError):
                    pass

            title_content: List[dict] = [
                {"component": "span", "props": {"class": "text-body-2 font-weight-medium"}, "text": title_text},
                {"component": "VSpacer"},
                {"component": "VChip", "props": {"size": "x-small", "variant": "tonal"}, "text": f"{count} 项"},
            ]
            if total_size > 0:
                title_content.append({"component": "VChip", "props": {
                    "size": "x-small", "variant": "tonal", "color": "teal", "class": "ml-1",
                }, "text": self._format_size(total_size)})
            # 整组勾选：全部已选 → 点击取消；否则点击全选
            if toggle_group_api:
                title_content.append({
                    "component": "VBtn",
                    "props": {
                        "icon": "mdi-checkbox-marked" if all_selected else "mdi-checkbox-blank-outline",
                        "size": "x-small",
                        "variant": "flat" if all_selected else "outlined",
                        "color": "success" if all_selected else "grey-darken-1",
                        "class": "ma-0 pa-0 ml-2",
                        "title": "整组勾选/取消",
                    },
                    "events": {"click": {"api": toggle_group_api, "method": "get",
                                         "params": {"category": prefix,
                                                    "idxs": ",".join(str(i) for i in child_idxs)}}},
                })

            # 展开后的子项列表
            child_rows = []
            for flat_idx, child in group_pairs:
                child_key = f"{prefix}:{flat_idx}"
                child_path = child.get(path_key, "")
                child_display = self._ellipsize_middle(child_path, 64)
                child_sub = subtitle_fn(child, 1) if subtitle_fn else ""
                child_rows.append(self._item_row(
                    key=child_key, title=child_display, subtitle=child_sub,
                    is_selected=child_key in selected, toggle_api=toggle_api,
                    delete_api=delete_api, delete_params={"type": delete_type, "path": child_path},
                    title_attr=child_path if child_display != child_path else "",
                ))

            panels.append({
                "component": "VExpansionPanels",
                "props": {"variant": "accordion", "class": "mb-1"},
                "content": [{
                    "component": "VExpansionPanel",
                    "content": [{
                        "component": "VExpansionPanelTitle",
                        "content": [
                            {"component": "div", "props": {"class": "d-flex align-center flex-grow-1 min-width-0"}, "content": title_content},
                        ],
                    }, {
                        "component": "VExpansionPanelText",
                        "content": [
                            {"component": "div", "props": {
                                "class": "text-caption text-medium-emphasis mb-1",
                                "style": "word-break: break-all;",
                                **({"title": parent} if sub_path != parent else {}),
                            }, "text": sub_path},
                            *child_rows,
                        ],
                    }],
                }],
            })
        return panels

    def _orphan_media_dir_rows(self, items, selected, toggle_api, delete_api, max_groups=100):
        """孤儿媒体目录专用渲染：每个目录一个可展开面板。

        与普通 _grouped_rows 的差异：孤儿媒体目录本身就是一个"目录项"，
        展开后需要显示该目录内所有元数据文件的清单（文件名/扩展名/大小），
        以及从 TransferHistory 反查到的对应下载源文件路径——让用户在删除前
        能看清"这个目录里到底有啥、当初从哪个源整理过来的"。
        """
        panels = []
        for idx, item in enumerate(items[:max_groups]):
            key = f"o:{idx}"
            path = item.get("path", "")
            files = item.get("files") or []
            src_paths = item.get("src_paths") or []
            size = item.get("size", 0) or 0
            file_types = item.get("file_types", "")
            is_selected = key in selected

            # checkbox 三态视觉（v0.5.13 教训）
            if is_selected:
                cb_variant, cb_color, cb_icon = "flat", "success", "mdi-checkbox-marked"
                row_class, row_style = "rounded border mb-1 px-2 bg-success-lighten-4", "border-left: 4px solid #66BB6A;"
                title_color = "text-success"
            else:
                cb_variant, cb_color, cb_icon = "outlined", "grey-darken-1", "mdi-checkbox-blank-outline"
                row_class, row_style = "rounded border mb-1 px-2", ""
                title_color = "text-caption"

            checkbox = {
                "component": "VBtn",
                "props": {"icon": cb_icon, "size": "small", "variant": cb_variant,
                          "color": cb_color, "class": "ma-0 pa-0 mr-2"},
                "events": {"click": {"api": toggle_api, "method": "post",
                                     "params": {"key": key}}},
            }
            title_block = {
                "component": "span",
                "props": {"class": f"text-caption {title_color}",
                          "style": "font-family: monospace; word-break: break-all;"},
                "text": path,
            }

            panel_content = []

            # 元数据行：文件数、大小、类型分布
            meta_props = {"class": "d-flex align-center gap-2 mb-2 text-caption"}
            if row_style:
                meta_props["style"] = row_style
            meta_content = []
            meta_content.append({"component": "VChip", "props": {
                "size": "x-small", "variant": "tonal", "color": "orange",
            }, "text": f"文件 {len(files)} 个"})
            meta_content.append({"component": "VChip", "props": {
                "size": "x-small", "variant": "tonal",
            }, "text": f"占用 {self._format_size(size)}"})
            if file_types:
                meta_content.append({"component": "VChip", "props": {
                    "size": "x-small", "variant": "tonal", "color": "info",
                }, "text": file_types})
            _link_count = item.get("link_count")
            _broken_count = item.get("broken_link_count")
            if _link_count is None:
                _link_count = sum(1 for f in files if f.get("is_link"))
            if _broken_count is None:
                _broken_count = sum(1 for f in files if f.get("link_broken"))
            if _link_count:
                meta_content.append({"component": "VChip", "props": {
                    "size": "x-small", "variant": "tonal", "color": "info",
                }, "text": f"软链 {_link_count} 个"})
                meta_content.append({"component": "VChip", "props": {
                    "size": "x-small", "variant": "tonal",
                    "color": "error" if _broken_count else "success",
                }, "text": f"断链 {_broken_count} 个" if _broken_count else "链接均有效"})
            meta_content.append({"component": "VSpacer"})
            meta_content.append({
                "component": "VBtn", "props": {
                    "size": "x-small", "variant": "outlined", "color": "error",
                },
                "text": "删除本目录",
                "events": {"click": {"api": delete_api, "method": "post",
                                     "params": {"type": "orphan_media_dir", "path": path}}},
            })
            panel_content.append({"component": "div", "props": meta_props, "content": meta_content})

            # 文件清单
            file_list = []
            if files:
                for f in files[:100]:
                    _is_link = bool(f.get("is_link"))
                    _broken = bool(f.get("link_broken"))
                    _row_meta = [
                        {"component": "VChip", "props": {
                            "size": "x-small", "variant": "tonal",
                        }, "text": f.get("ext", "")},
                        {"component": "span", "props": {
                            "class": "text-caption ml-2",
                        }, "text": self._format_size(f.get("size", 0))},
                    ]
                    if _is_link:
                        _row_meta.append({"component": "VChip", "props": {
                            "size": "x-small", "variant": "tonal", "color": "info",
                            "class": "ml-2",
                        }, "text": "软链"})
                        _row_meta.append({"component": "VChip", "props": {
                            "size": "x-small", "variant": "flat",
                            "color": "error" if _broken else "success",
                            "class": "ml-1",
                        }, "text": "断链" if _broken else "有效"})
                    _row_children = [{
                        "component": "div",
                        "props": {"class": "d-flex align-center w-100"},
                        "content": [
                            {"component": "span", "props": {
                                "class": "font-mono",
                                "style": "color: rgba(var(--v-theme-on-surface), 0.9); word-break: break-all;"
                            }, "text": f.get("rel_path", f.get("name", ""))},
                            {"component": "VSpacer"},
                        ] + _row_meta,
                    }]
                    if _is_link and f.get("link_target"):
                        _row_children.append({"component": "div", "props": {
                            "class": "text-caption font-mono",
                            "style": (
                                "word-break: break-all; padding-left: 12px; "
                                + ("color: rgba(var(--v-theme-error), 0.95);" if _broken
                                   else "color: rgba(var(--v-theme-on-surface), 0.55);")
                            ),
                        }, "text": "→ " + str(f.get("link_target"))})
                    file_list.append({
                        "component": "div",
                        "props": {"class": "py-0-5 text-caption"},
                        "content": _row_children,
                    })
                if len(files) > 100:
                    file_list.append({
                        "component": "div",
                        "props": {"class": "text-caption text-medium-emphasis"},
                        "text": f"… 还有 {len(files) - 100} 个文件未显示",
                    })
            else:
                file_list.append({
                    "component": "div",
                    "props": {"class": "text-caption text-medium-emphasis"},
                    "text": "目录内无文件（可能是空目录或已清空）",
                })
            panel_content.append({"component": "div", "props": {"class": "mb-2"}, "content": file_list})

            # 对应源文件路径（反查 TransferHistory）
            src_block = []
            if src_paths:
                src_title = f"对应下载源文件（{len(src_paths)} 条记录）"
                if len(src_paths) > 3:
                    shown = src_paths[:3]
                    more = len(src_paths) - 3
                else:
                    shown, more = src_paths, 0
                src_content = [{"component": "div", "props": {
                    "class": "text-caption font-mono",
                    "style": "word-break: break-all; color: rgba(var(--v-theme-primary), 1);",
                }, "text": s} for s in shown]
                if more > 0:
                    src_content.append({"component": "div", "props": {
                        "class": "text-caption text-medium-emphasis",
                    }, "text": f"… 还有 {more} 条记录"})
                src_block.append({"component": "VAlert", "props": {
                    "type": "success", "variant": "tonal", "density": "compact",
                }, "text": src_title, "content": src_content})
            else:
                src_block.append({"component": "VAlert", "props": {
                    "type": "warning", "variant": "tonal", "density": "compact",
                }, "text": "整理历史中无该目录的源文件记录，源文件可能已删除；若源文件仍在下载目录，会按作品名兜底列出"})
            panel_content.extend(src_block)

            # 单个文件一行显示，避免 _item_row 的 checkbox 干扰列表；用手动构建
            # 折叠状态也直接给出文件预览，避免必须展开才知道是什么
            _names = [str(f.get("rel_path") or f.get("name") or "") for f in files[:3]]
            _preview = "、".join([n for n in _names if n])
            if not files:
                _preview = "旧版本缓存缺少文件明细，请重新扫描"
            elif len(files) > 3:
                _preview = f"{_preview} 等 {len(files)} 个文件"
            else:
                _preview = f"{_preview}（共 {len(files)} 个文件）"
            if src_paths:
                _preview = f"{_preview}｜源文件 {len(src_paths)} 条"
            else:
                _preview = f"{_preview}｜整理历史无源文件记录"
            if _link_count:
                _preview = f"{_preview}｜软链 {_link_count} 个（断链 {_broken_count} 个）"
            info_block = {
                "component": "div",
                "props": {"class": "d-flex flex-column"},
                "content": [
                    title_block,
                    {"component": "span",
                     "props": {"class": "text-caption text-medium-emphasis",
                               "style": "word-break: break-all;"},
                     "text": _preview},
                ],
            }
            row_content = [checkbox, info_block]
            row_props: Dict[str, Any] = {"density": "compact", "class": row_class}
            if row_style:
                row_props["style"] = row_style
            row_item = {"component": "VListItem", "props": row_props, "content": row_content}

            panels.append({
                "component": "VExpansionPanels",
                "props": {"variant": "accordion", "class": "mb-2"},
                "content": [{
                    "component": "VExpansionPanel",
                    "content": [
                        {"component": "VExpansionPanelTitle",
                         "content": [row_item]},
                        {"component": "VExpansionPanelText", "content": panel_content},
                    ],
                }],
            })
        return panels

    @staticmethod
    def _ellipsize_middle(path: str, max_len: int = 48) -> str:
        """路径过长时省略中间部分，保留头部与尾部，避免撑坏卡片布局。

        例如 /media/tv/未分类/...长段.../Season 1/xxx.strm 会变成
        /media/tv/未分…xxx.strm。max_len 为总长度阈值，超过才裁剪。
        """
        if not path or len(path) <= max_len:
            return path or ""
        # 保留尾部文件名与足够多的尾部路径，中间用省略号
        tail = max(24, max_len // 3)
        head = max_len - tail - 1
        return path[:head] + "…" + path[-tail:]

    def _entity_card_rows(self, items: List[Dict[str, Any]], selected: dict,
                          toggle_api: str, delete_api: str, category_prefix: str = "l",
                          max_groups: int = 100) -> List[dict]:
        """库内实体文件专用渲染：每条一个横排卡片（文件图标块 + 名称 + 大小/时间 + 操作）。

        与其他分类的差异：实体文件没有海报封面，用"扩展名图标块"替代；卡片在网格中
        横排一排可容纳多个。子项 key 统一为「分类前缀:原始下标」，与
        _visible_keys / _item_by_index 保持一致，勾选与删除定位必然对应同一条目。
        """
        ext_icon = {
            ".mkv": ("mdi-movie-open", "indigo"), ".mp4": ("mdi-movie-open", "indigo"),
            ".avi": ("mdi-movie-open", "indigo"), ".ts": ("mdi-movie-open", "indigo"),
            ".m4v": ("mdi-movie-open", "indigo"), ".iso": ("mdi-disc", "blue-grey"),
            ".rmvb": ("mdi-movie-open", "indigo"), ".wmv": ("mdi-movie-open", "indigo"),
            ".strm": ("mdi-link-variant", "teal"),
        }
        rows = []
        for flat_idx, item in list(enumerate(items))[:100]:
            key = f"{category_prefix}:{flat_idx}"
            path = item.get("path") or ""
            name = os.path.basename(path) or path
            size = 0
            try:
                size = int(item.get("size") or 0)
            except (TypeError, ValueError):
                size = 0
            mtime = item.get("mtime")
            media_dir = item.get("media_dir") or os.path.basename(os.path.dirname(path))
            category = item.get("category") or ""
            is_selected = key in selected

            ext = os.path.splitext(name)[1].lower()
            icon, color = ext_icon.get(ext, ("mdi-file-video-outline", "blue-grey"))

            if is_selected:
                card_class, card_style = "rounded border bg-success-lighten-4", "border: 2px solid #66BB6A;"
                cb_variant, cb_color, cb_icon = "flat", "success", "mdi-checkbox-marked"
            else:
                card_class, card_style = "rounded border", ""
                cb_variant, cb_color, cb_icon = "outlined", "grey-darken-1", "mdi-checkbox-blank-outline"

            # 图标块（替代海报封面）
            icon_block = {
                "component": "div",
                "props": {
                    "class": "rounded d-flex align-center justify-center flex-shrink-0",
                    "style": "width:64px;height:88px;background:rgba(var(--v-theme-surface-variant),0.45);",
                },
                "content": [{"component": "VIcon", "props": {"icon": icon, "size": "34", "color": color}}],
            }

            # 名称（中间省略 + 悬停完整）
            disp_name = self._ellipsize_middle(name, 26)
            name_props: Dict[str, Any] = {"class": "text-body-2 font-weight-medium", "style": "word-break: break-all; line-height:1.2;"}
            if disp_name != name:
                name_props["title"] = name
            info = [
                {"component": "div", "props": name_props, "text": disp_name},
            ]
            # 大小 + 分类 chips
            chips = []
            if size > 0:
                chips.append({"component": "VChip", "props": {"size": "x-small", "variant": "tonal", "color": "teal", "class": "mr-1"}, "text": self._format_size(size)})
            if category:
                chips.append({"component": "VChip", "props": {"size": "x-small", "variant": "tonal", "class": "mr-1"}, "text": category})
            if chips:
                info.append({"component": "div", "props": {"class": "d-flex flex-wrap mt-1"}, "content": chips})
            # 时间 + 目录
            sub = []
            if mtime:
                try:
                    sub.append(datetime.fromtimestamp(float(mtime)).strftime("%Y-%m-%d"))
                except (ValueError, OSError, OverflowError):
                    pass
            if media_dir:
                sub.append(media_dir)
            if sub:
                info.append({"component": "div", "props": {"class": "text-caption text-medium-emphasis mt-1", "style": "word-break:break-all;"}, "text": "｜".join(sub)})

            info_block = {"component": "div", "props": {"class": "d-flex flex-column flex-grow-1 ml-2 min-width-0"}, "content": info}

            checkbox = {
                "component": "VBtn",
                "props": {"icon": cb_icon, "size": "small", "variant": cb_variant, "color": cb_color, "class": "ma-0 pa-0 mr-1"},
                "events": {"click": {"api": toggle_api, "method": "post", "params": {"key": key}}},
            }
            delete_btn = {
                "component": "VBtn",
                "props": {"size": "x-small", "variant": "flat", "color": "error", "density": "comfortable"},
                "text": "删除",
                "events": {"click": {"api": delete_api, "method": "post",
                                     "params": {"type": "library_entity", "path": path}}},
            }
            action_row = {"component": "div", "props": {"class": "d-flex align-center mt-2"}, "content": [checkbox, {"component": "VSpacer"}, delete_btn]}

            card_content = [
                {"component": "div", "props": {"class": "d-flex"}, "content": [icon_block, info_block]},
                action_row,
            ]
            card_props: Dict[str, Any] = {"variant": "outlined", "class": card_class, "height": "100%"}
            if card_style:
                card_props["style"] = card_style
            rows.append({
                "component": "VCard",
                "props": card_props,
                "content": [{"component": "VCardText", "props": {"class": "pa-2"}, "content": card_content}],
            })
        return rows

    def _emby_watched_rows(self, items, selected, toggle_api, delete_api, max_groups=100,
                           search_api: str = ""):
        """Emby 已看/久不看资源专用渲染：每条一个横排卡片（大封面 + 信息 + 操作）。

        卡片在网格中横排，一排可容纳多个；封面放大到约 84x118（海报比例），
        下方显示标题、年份/类型、原因与最近观看时间，底部为勾选 + 删除。
        封面缺失时用标题首字占位。
        """
        rows = []
        for idx, item in enumerate(items[:max_groups]):
            # key 用原始下标：筛选后仍能正确定位到未筛选列表中的同一条目
            key = f"w:{item.get('_idx', idx)}"
            title = item.get("title") or ""
            year = item.get("year") or ""
            itype = item.get("type") or ""
            reason = item.get("reason") or ""
            last_played = item.get("last_played") or ""
            image = item.get("image") or ""
            item_id = item.get("item_id") or ""
            path = item.get("path") or ""
            is_selected = key in selected

            # 选中态：卡片描边高亮 + 勾选框变绿
            if is_selected:
                card_class = "rounded border bg-success-lighten-4"
                card_style = "border: 2px solid #66BB6A;"
                cb_variant, cb_color, cb_icon = "flat", "success", "mdi-checkbox-marked"
            else:
                card_class = "rounded border"
                card_style = ""
                cb_variant, cb_color, cb_icon = "outlined", "grey-darken-1", "mdi-checkbox-blank-outline"

            # 封面块：大尺寸海报，有图用 VImg，无图用标题首字占位
            cover_w, cover_h = 84, 118
            if image:
                cover = {"component": "VImg", "props": {
                    "src": image, "width": cover_w, "height": cover_h, "cover": True,
                    "class": "rounded", "style": "flex-shrink: 0;",
                }}
            else:
                cover = {"component": "div", "props": {
                    "class": "rounded d-flex align-center justify-center text-h6 font-weight-bold",
                    "style": f"width: {cover_w}px; height: {cover_h}px; flex-shrink: 0; background: rgba(var(--v-theme-primary), 0.15); color: rgba(var(--v-theme-primary), 1);",
                }, "text": (title or "?")[:1]}

            # 标题行：标题（可换行）+ 年份/类型 chips
            title_row = [{"component": "span", "props": {
                "class": "text-subtitle-2 font-weight-medium", "style": "word-break: break-all; line-height: 1.2;",
            }, "text": title or "(未知)"}]
            info_content = []
            info_content.append({"component": "div", "props": {"class": "d-flex align-center flex-wrap"}, "content": title_row})
            # 年份/类型 chips 行
            chips = []
            if year:
                chips.append({"component": "VChip", "props": {"size": "x-small", "variant": "tonal", "class": "mr-1"}, "text": str(year)})
            if itype == "movie":
                chips.append({"component": "VChip", "props": {"size": "x-small", "variant": "tonal", "color": "info", "class": "mr-1"}, "text": "电影"})
            elif itype == "series":
                chips.append({"component": "VChip", "props": {"size": "x-small", "variant": "tonal", "color": "primary", "class": "mr-1"}, "text": "剧集"})
            if chips:
                info_content.append({"component": "div", "props": {"class": "d-flex flex-wrap mt-1"}, "content": chips})

            # 原因 + 最近观看
            sub_parts = []
            if reason:
                sub_parts.append(reason)
            if last_played:
                sub_parts.append(f"最近观看 {last_played[:10]}")
            sub_text = "｜".join(sub_parts) if sub_parts else "—"
            info_content.append({"component": "div", "props": {
                "class": "text-caption text-medium-emphasis mt-1", "style": "word-break: break-all;",
            }, "text": sub_text})

            # 资源路径行：过长时省略中间部分，悬停用原生 title 显示完整路径。
            # 注意：不能用 VTooltip —— PageRender 的 JSON 渲染器把 content 当作
            # 默认 slot（tooltip 内容）渲染，VTooltip 没有 activator（触发元素）时
            # 既显示不了内容也显示不了触发元素，整行会消失。改用 div + title 属性
            # （浏览器原生悬停提示），最稳妥。
            if path:
                display_path = self._ellipsize_middle(path, 44)
                path_props = {
                    "class": "text-caption text-medium-emphasis mt-1",
                    "style": "word-break: break-all;",
                }
                # 有省略时用原生 title 悬停显示完整路径
                if display_path != path:
                    path_props["title"] = path
                path_row = {
                    "component": "div",
                    "props": path_props,
                    "text": display_path,
                }
                info_content.append(path_row)

            info_block = {"component": "div", "props": {"class": "d-flex flex-column flex-grow-1 min-width-0"}, "content": info_content}

            # 勾选 + 删除 操作行
            checkbox = {
                "component": "VBtn",
                "props": {"icon": cb_icon, "size": "small", "variant": cb_variant,
                          "color": cb_color, "class": "ma-0 pa-0 mr-1"},
                "events": {"click": {"api": toggle_api, "method": "post",
                                     "params": {"key": key}}},
            }
            delete_btn = {
                "component": "VBtn",
                "props": {"size": "x-small", "variant": "flat", "color": "error", "density": "comfortable"},
                "text": "删除",
                "events": {"click": {"api": delete_api, "method": "post",
                                     "params": {"type": "emby_watched", "path": path, "item_id": item_id, "title": title}}},
            }
            # 只看这条：点击标题把该条目标题设为关键词搜索（服务端过滤，
            # 全选/删除都只作用于匹配结果，避免前端假筛选导致删错范围）
            only_btn = {
                "component": "VBtn",
                "props": {"size": "x-small", "variant": "text", "color": "deep-purple", "density": "comfortable", "class": "px-1"},
                "text": "只看这条",
                "events": {"click": {"api": search_api, "method": "get",
                                     "params": {"keyword": title}}},
            }
            action_row = {"component": "div", "props": {"class": "d-flex align-center mt-2"},
                          "content": [checkbox, only_btn, {"component": "VSpacer"}, delete_btn]}

            # 主体：封面 + 信息列 + 操作行
            card_content = [
                {"component": "div", "props": {"class": "d-flex"}, "content": [
                    cover,
                    {"component": "div", "props": {"class": "d-flex flex-column flex-grow-1 ml-2"}, "content": [info_block]},
                ]},
                action_row,
            ]

            card_props: Dict[str, Any] = {"variant": "outlined", "class": card_class, "height": "100%"}
            if card_style:
                card_props["style"] = card_style
            rows.append({
                "component": "VCard",
                "props": card_props,
                "content": [{"component": "VCardText", "props": {"class": "pa-2"}, "content": card_content}],
            })
        return rows

    def get_page(self) -> Optional[List[dict]]:
        """返回插件详情页面：扫描结果、统计与操作区。"""
        results = self._scan_results
        summary = results.get("summary", {})
        broken = results.get("broken_symlinks", [])
        empty = results.get("empty_dirs", [])
        failed = results.get("failed_transfers", [])

        total = summary.get("total", 0)
        has_results = total > 0

        api_token = settings.API_TOKEN
        scan_api = f"plugin/MediaGarbageCleaner/scan?token={api_token}"
        delete_all_api = f"plugin/MediaGarbageCleaner/delete_all?token={api_token}"
        delete_api = f"plugin/MediaGarbageCleaner/delete?token={api_token}"
        toggle_api = f"plugin/MediaGarbageCleaner/toggle_select?token={api_token}"
        select_clear_api = f"plugin/MediaGarbageCleaner/select_clear?token={api_token}"
        batch_delete_api = f"plugin/MediaGarbageCleaner/batch_delete_selected?token={api_token}"
        refresh_api = f"plugin/MediaGarbageCleaner/refresh?token={api_token}"
        # 整组勾选：_grouped_rows 内部读取该地址，避免每处调用都传参
        self._toggle_group_api = f"plugin/MediaGarbageCleaner/toggle_group?token={api_token}"
        # 一次确认删除：点击即执行，严谨性由删除前的实时校验保证
        request_selected_api = f"plugin/MediaGarbageCleaner/request_delete?mode=selected&immediate=1&token={api_token}"
        request_all_api = f"plugin/MediaGarbageCleaner/request_delete?mode=all&immediate=1&token={api_token}"

        # 每个分类各自的全选/反选按钮（按分组独立选择，不互相干扰）
        cat_sel = lambda prefix: [
            self._section_header_btn("全选", "mdi-select-all",
                                     f"plugin/MediaGarbageCleaner/select_category?category={prefix}&mode=all&token={api_token}"),
            self._section_header_btn("反选", "mdi-select-inverse",
                                     f"plugin/MediaGarbageCleaner/select_category?category={prefix}&mode=invert&token={api_token}"),
        ]

        selected = self._selected or {}
        selected_count = len(selected)

        # 顶部提醒区：仅保留选中摘要
        head_alerts: List[dict] = []
        if selected_count:
            try:
                sel_size = self._format_size(self._sum_items_size(self._resolve_selected_items()))
            except Exception:
                sel_size = "未知"
            head_alerts.append({
                "component": "VAlert",
                "props": {"type": "info", "variant": "tonal", "density": "compact", "class": "mb-4"},
                "text": f"已选中 {selected_count} 项，预计释放 {sel_size}。点击「删除选中」立即执行；"
                        f"命中保护规则或前提不再成立的项会被自动跳过并单独报告。",
            })

        # 统计口径：只显示数量大于 0 的类别卡片
        stat_defs = [
            ("断链软链接", "broken_symlinks", "b", "mdi-link-variant-off", "error", "指向已丢失的目标"),
            ("硬链接", "hardlinks", "h", "mdi-link-variant", "secondary", "可清理的冗余硬链"),
            ("重复文件", "duplicates", "d", "mdi-file-compare", "deep-purple", "内容相同的独立副本"),
            ("空目录", "empty_dirs", "e", "mdi-folder-remove-outline", "warning", "无内容的目录"),
            ("失败整理记录", "failed_transfers", "f", "mdi-alert-circle-outline", "info", "整理失败的记录"),
            ("孤儿 strm", "orphan_streams", "s", "mdi-cloud-off", "deep-orange", "源目录已删除"),
            ("未整理资源", "untransferred", "u", "mdi-download-off", "cyan", "下载目录中未入库"),
            ("零字节文件", "zero_byte", "z", "mdi-file-remove-outline", "lime", "无内容残留"),
            ("库内实体文件", "library_entity", "l", "mdi-file-video-outline", "teal", "直接占库空间"),
            ("下载库冗余", "download_duplicate_of_entity", "r", "mdi-file-tray-arrow-up-outline", "light-green", "库内已有实体副本"),
            ("孤儿媒体目录", "orphan_media_dir", "o", "mdi-folder-account-off-outline", "orange", "只剩刮削元数据"),
            ("Emby已看/久不看", "emby_watched", "w", "mdi-eye-check-outline", "purple", "媒体服务器观看联动"),
        ]
        # 统计 chip：紧凑展示，点击可只看该类，再点恢复全部
        filter_api = f"plugin/MediaGarbageCleaner/filter_category?token={api_token}"
        show_all_api = f"plugin/MediaGarbageCleaner/filter_category?category=&token={api_token}"
        stat_chips: List[dict] = []
        zero_titles: List[str] = []
        for _title, _key, _prefix, _icon, _color, _subtitle in stat_defs:
            _cnt = summary.get(_key, 0)
            if _cnt:
                stat_chips.append(self._stat_card(
                    _title, str(_cnt), _icon, _color, _subtitle,
                    filter_api=filter_api, prefix=_prefix,
                    active=(self._category_filter == _prefix),
                ))
            else:
                zero_titles.append(_title)

        top_blocks: List[dict] = []
        # 最近一次删除结果提示条：置顶显示，确保删除后用户必然看到结果
        _notice = self._notice_alert()
        if _notice:
            top_blocks.append(_notice)
        # 说明区收敛：只保留一行操作提示 + 折叠的扫描范围说明，
        # 避免大段文字长期占据详情页上半屏。
        top_blocks.append({
            "component": "div",
            "props": {"class": "d-flex align-center flex-wrap mb-1"},
            "content": [
                {"component": "VIcon", "props": {"icon": "mdi-information-outline", "size": "x-small", "color": "info", "class": "mr-1"}},
                {"component": "span", "props": {"class": "text-caption text-medium-emphasis"},
                 "text": "勾选后「删除选中」或「全部删除」；点下方分类 chip 可只看该类"},
            ],
        })
        # 保护规则：折叠展示，默认收起
        top_blocks.append({
            "component": "VExpansionPanels",
            "props": {"variant": "accordion", "class": "mb-1"},
            "content": [{
                "component": "VExpansionPanel",
                "content": [
                    {"component": "VExpansionPanelTitle", "props": {"class": "text-caption py-1"},
                     "content": [{"component": "VIcon", "props": {"icon": "mdi-shield-lock-outline", "size": "x-small", "color": "success", "class": "mr-1"}},
                                 {"component": "span", "text": "保护规则与扫描范围（点击展开）"}]},
                    {"component": "VExpansionPanelText", "content": [
                        {"component": "div", "props": {"class": "text-caption text-medium-emphasis"},
                         "text": "扫描 12 类：断链 / 硬链 / 重复 / 空目录 / 失败记录 / 孤儿 strm / 未整理 / 库内实体 / 下载库冗余 / 零字节 / 孤儿目录 / Emby已看。删除后自动刷新并推送通知。"},
                        {"component": "div", "props": {"class": "text-caption text-medium-emphasis mt-1"},
                         "text": "保护：命中「勿删/保种/契约」等标记的路径不扫描不删；做种或下载中的文件不算未整理；未整理删除前反查整理记录；下载库冗余需媒体库实体副本存在；孤儿目录删除前复核无有效视频；删除默认走回收站可恢复。"},
                    ]},
                ],
            }],
        })
        if has_results:
            # 扫描结果一行汇总（替换原先独立的大段提示）
            _zero_hint = ""
            if zero_titles:
                _zero_hint = f"｜{'、'.join(zero_titles[:3])}{' 等' if len(zero_titles) > 3 else ''} 为 0"
            top_blocks.append({
                "component": "div", "props": {"class": "text-caption text-medium-emphasis mb-1"},
                "text": f"扫描完成：{total} 项可清理{_zero_hint}",
            })
            # 统计 chip 行：紧凑展示，点击只看该类
            if stat_chips:
                top_blocks.append({
                    "component": "div", "props": {"class": "d-flex flex-wrap align-center mb-1"},
                    "content": stat_chips,
                })
            # 分类视图提示：显示当前只看哪一类，并提供一键恢复
            if self._category_filter:
                _cur_title = next((t for t, _k, p, *_ in stat_defs if p == self._category_filter), "")
                top_blocks.append({
                    "component": "VAlert",
                    "props": {"type": "info", "variant": "tonal", "density": "compact",
                              "class": "mb-2", "prepend-icon": "mdi-filter-variant"},
                    "content": [{
                        "component": "div", "props": {"class": "d-flex align-center flex-wrap"},
                        "content": [
                            {"component": "span", "text": f"当前只看：{_cur_title}"},
                            {"component": "VSpacer"},
                            {"component": "VBtn", "props": {
                                "size": "x-small", "variant": "flat", "color": "info",
                                "class": "text-none", "prepend-icon": "mdi-filter-off",
                            }, "text": "显示全部",
                             "events": {"click": {"api": show_all_api, "method": "get"}}},
                        ],
                    }],
                })

        page: List[dict] = head_alerts + top_blocks + [
            {"component": "VRow", "content": [
                self._action_button("开始扫描", "mdi-magnify-scan", "primary", scan_api, method="get"),
                self._action_button(f"删除选中 ({selected_count})" if selected_count else "删除选中", "mdi-delete", "error", request_selected_api, method="get", disabled=selected_count == 0),
                # 存在任一筛选（分类视图或 Emby 细分筛选）时禁用「全部删除」：
                # 此时页面只展示筛选后的部分条目，用户看不到其余项，
                # 若仍可一键删全部极易造成误删。清除筛选后按钮自动可用。
                self._action_button(
                    (f"全部删除 ({total})" if total else "全部删除")
                    if not (self._category_filter or self._emby_filter_active()) else "全部删除（请先清除筛选）",
                    "mdi-delete-alert", "error", request_all_api, method="get",
                    disabled=(not has_results) or bool(self._category_filter) or self._emby_filter_active()),
                self._action_button("清空选择", "mdi-close-circle", "grey", select_clear_api, method="get", disabled=selected_count == 0),
            ]},
            {"component": "VRow", "content": [
                self._action_button("刷新视图", "mdi-refresh", "info", refresh_api, method="get", disabled=not has_results),
            ]},
        ]

        # 断链软链接（按父目录分组）
        if broken and self._cat_visible("b"):
            rows = self._grouped_rows(
                broken, "b", selected, toggle_api, delete_api,
                subtitle_fn=lambda item, count: f"目标：{item.get('target', '')}" if item.get("target") else "",
                delete_type="broken_symlink",
            )
            page.append(self._section_card("断链软链接", "mdi-link-variant-off", "error", len(broken), rows, header_actions=cat_sel("b")))

        # 硬链接（按父目录分组）
        hardlinks = results.get("hardlinks", [])
        if hardlinks and self._cat_visible("h"):
            rows = self._grouped_rows(
                hardlinks, "h", selected, toggle_api, delete_api,
                subtitle_fn=lambda item, count: f"inode {item.get('inode', '')}｜共 {item.get('link_count', 1)} 个链接" + (f"（含 {count} 项）" if count > 1 else ""),
                delete_type="hardlink",
            )
            page.append(self._section_card("硬链接（可清理冗余）", "mdi-link-variant", "secondary", len(hardlinks), rows, header_actions=cat_sel("h")))

        # 重复文件（按父目录分组）
        duplicates = results.get("duplicates", [])
        if duplicates and self._cat_visible("d"):
            rows = self._grouped_rows(
                duplicates, "d", selected, toggle_api, delete_api,
                subtitle_fn=lambda item, count: f"同组共 {item.get('group_count', 1)} 份{'｜含 ' + str(count) + ' 项' if count > 1 else ''}{'｜建议保留' if item.get('keep') else '｜可清理'}",
                delete_type="duplicate",
            )
            page.append(self._section_card("重复文件（内容相同）", "mdi-file-compare", "deep-purple", len(duplicates), rows, header_actions=cat_sel("d")))

        # 空目录（按父目录分组）
        if empty and self._cat_visible("e"):
            rows = self._grouped_rows(
                empty, "e", selected, toggle_api, delete_api,
                subtitle_fn=lambda item, count: f"含 {count} 个空目录" if count > 1 else "",
                delete_type="empty_dir",
            )
            page.append(self._section_card("空目录", "mdi-folder-remove-outline", "warning", len(empty), rows, header_actions=cat_sel("e")))

        # 失败整理记录（按作品名分组）
        if failed and self._cat_visible("f"):
            rows = self._grouped_rows(
                failed, "f", selected, toggle_api, delete_api,
                path_key="src", title_key="title",
                subtitle_fn=lambda item, count: f"{item.get('errmsg', '')[:60]}{'（+ ' + str(count) + ' 条）' if count > 1 else ''}",
                delete_type="failed_transfer",
            )
            page.append(self._section_card("失败整理记录", "mdi-alert-circle-outline", "info", len(failed), rows, header_actions=cat_sel("f")))

        # 孤儿 strm（按父目录分组）
        orphans = results.get("orphan_streams", [])
        if orphans and self._cat_visible("s"):
            rows = self._grouped_rows(
                orphans, "s", selected, toggle_api, delete_api,
                subtitle_fn=lambda item, count: f"网盘: {item.get('disk', '')}{'（+ ' + str(count) + ' 个）' if count > 1 else ''}",
                delete_type="orphan_stream",
            )
            page.append(self._section_card("孤儿 strm（源目录已删）", "mdi-cloud-off", "deep-orange", len(orphans), rows, header_actions=cat_sel("s")))

        # 下载目录未整理资源（按父目录分组）
        untransferred = results.get("untransferred", [])
        if untransferred and self._cat_visible("u"):
            rows = self._grouped_rows(
                untransferred, "u", selected, toggle_api, delete_api,
                subtitle_fn=lambda item, count: f"目录: {item.get('parent', '')}｜大小: {self._format_size(item.get('size', 0))}{'（+ ' + str(count) + ' 个）' if count > 1 else ''}",
                delete_type="untransferred",
            )
            page.append(self._section_card("下载目录未整理资源", "mdi-download-off", "cyan", len(untransferred), rows, header_actions=cat_sel("u")))

        # 媒体库实体文件（非软链，直接占库空间）
        library_entity = results.get("library_entity", [])
        if library_entity and self._cat_visible("l"):
            total_entity_size = self._format_size(self._sum_items_size([{"path": i.get("path", "")} for i in library_entity]))
            page.append({
                "component": "VAlert", "props": {"type": "info", "variant": "tonal", "density": "compact", "class": "mb-2"},
                "text": f"共 {len(library_entity)} 个实体文件，合计占用 {total_entity_size}。这些是拷贝或直落进库的，不走下载器更新链路。删除后需重新整理为软链才能恢复播放。",
            })
            rows = self._grouped_rows(
                library_entity, "l", selected, toggle_api, delete_api,
                subtitle_fn=lambda item, count: f"分类: {item.get('category', '')}｜{self._format_size(item.get('size', 0))}{'（+ ' + str(count) + ' 个）' if count > 1 else ''}",
                delete_type="library_entity",
            )
            page.append(self._section_card("媒体库实体文件", "mdi-file-video-outline", "teal", len(library_entity), rows, header_actions=cat_sel("l")))

        # 下载库冗余（媒体库已有实体副本）
        download_dup = results.get("download_duplicate_of_entity", [])
        if download_dup and self._cat_visible("r"):
            total_dup_size = self._format_size(self._sum_items_size([{"path": i.get("path", "")} for i in download_dup]))
            page.append({
                "component": "VAlert", "props": {"type": "success", "variant": "tonal", "density": "compact", "class": "mb-2"},
                "text": f"共 {len(download_dup)} 个，合计 {total_dup_size}。媒体库中已有独立实体副本，删除这些下载源不会丢失内容。删除前会实时复核前提是否仍然成立。",
            })
            rows = self._grouped_rows(
                download_dup, "r", selected, toggle_api, delete_api,
                subtitle_fn=lambda item, count: f"{self._format_size(item.get('size', 0))}｜{item.get('safe_reason', '')}{'（+ ' + str(count) + ' 个）' if count > 1 else ''}",
                delete_type="download_duplicate_of_entity",
            )
            page.append(self._section_card("下载库冗余（库内已有实体副本）", "mdi-file-tray-arrow-up-outline", "light-green", len(download_dup), rows, header_actions=cat_sel("r")))

        # 零字节文件（按父目录分组）
        zero_byte = results.get("zero_byte", [])
        if zero_byte and self._cat_visible("z"):
            page.append({
                "component": "VAlert", "props": {"type": "success", "variant": "tonal", "density": "compact", "class": "mb-2"},
                "text": f"共 {len(zero_byte)} 个零字节文件，不占用空间也不含内容，是最可以无条件清理的一类。删除前会复核文件仍为空。",
            })
            rows = self._grouped_rows(
                zero_byte, "z", selected, toggle_api, delete_api,
                subtitle_fn=lambda item, count: f"目录: {item.get('parent', '')}｜0 B{'（+ ' + str(count) + ' 个）' if count > 1 else ''}",
                delete_type="zero_byte",
            )
            page.append(self._section_card("零字节文件", "mdi-file-remove-outline", "lime", len(zero_byte), rows, header_actions=cat_sel("z")))

        # 孤儿媒体目录（只剩刮削元数据）—— 独立渲染，展开后显示文件清单和对应源文件
        orphan_media_dir = results.get("orphan_media_dir", [])
        if orphan_media_dir and self._cat_visible("o"):
            total_omd_size = self._format_size(self._sum_items_size([{"type": "orphan_media_dir", "path": i.get("path", "")} for i in orphan_media_dir]))
            stale_note = ""
            if any(not i.get("files") for i in orphan_media_dir):
                stale_note = " 当前部分结果为旧缓存、缺少文件明细，请点击「开始扫描」刷新。"
            page.append({
                "component": "VAlert", "props": {"type": "warning", "variant": "tonal", "density": "compact", "class": "mb-2",
                 "prepend-icon": "mdi-info-outline"},
                "text": f"共 {len(orphan_media_dir)} 个目录，合计 {total_omd_size}。展开每项可查看目录内的具体文件清单（文件名、扩展名、大小）以及当初从哪个下载源整理过来的路径。删除前会复核目录内确实没有有效视频。{stale_note}",
            })
            rows = self._orphan_media_dir_rows(
                orphan_media_dir, selected, toggle_api, delete_api,
            )
            page.append(self._section_card("孤儿媒体目录（只剩刮削元数据）", "mdi-folder-account-off-outline", "orange", len(orphan_media_dir), rows, header_actions=cat_sel("o")))

        # Emby 已看/久不看资源（带封面，多选一键删除）
        emby_watched = results.get("emby_watched", [])
        if emby_watched and self._cat_visible("w"):
            watched_count = sum(1 for i in emby_watched if i.get("reason") == "已看")
            unwatched_count = len(emby_watched) - watched_count
            # Emby 细分筛选：已看 / 久不看 分开，另有 电影 / 剧集 / 路径
            emby_filtered = self._emby_filtered(emby_watched)
            _cur = self._emby_filter or {}
            _cur_status = str(_cur.get("emby_status") or "")
            _cur_type = str(_cur.get("emby_type") or "")
            _cur_path = str(_cur.get("emby_path") or "")
            _has_filter = self._emby_filter_active()
            emby_filter_api = f"plugin/MediaGarbageCleaner/filter_emby?token={api_token}"
            clear_emby_api = f"plugin/MediaGarbageCleaner/filter_emby?key=&value=&token={api_token}"

            def _fchip(label: str, key: str, value: str, active: bool, color: str) -> dict:
                """构造一个可切换的 Emby 筛选按钮（再次点击同值即取消）。"""
                return {
                    "component": "VBtn",
                    "props": {
                        "size": "x-small", "class": "text-none mr-1 mb-1",
                        "variant": "flat" if active else "tonal",
                        "color": color if active else "grey-darken-1",
                        "prepend-icon": "mdi-check" if active else "",
                    },
                    "text": label,
                    "events": {"click": {"api": f"{emby_filter_api}&key={key}&value={value}", "method": "get"}},
                }

            filter_chips: List[dict] = [
                _fchip(f"已看 {watched_count}", "status", "watched", _cur_status == "watched", "success"),
                _fchip(f"久不看 {unwatched_count}", "status", "unwatched", _cur_status == "unwatched", "warning"),
                {"component": "div", "props": {"class": "mx-2", "style": "width:1px;height:20px;background:rgba(var(--v-theme-on-surface),0.2);"}},
                _fchip("电影", "type", "movie", _cur_type == "movie", "info"),
                _fchip("剧集", "type", "tv", _cur_type == "tv", "primary"),
            ]
            # 路径筛选：从当前结果提取关键路径前缀，按出现次数取前 8 个
            _prefix_counter: Dict[str, int] = {}
            for _it in emby_watched:
                _pf = self._emby_path_prefix(_it.get("path") or "")
                if _pf:
                    _prefix_counter[_pf] = _prefix_counter.get(_pf, 0) + 1
            _path_chips: List[dict] = []
            if _prefix_counter:
                _path_chips.append({"component": "div", "props": {
                    "class": "mx-2", "style": "width:1px;height:20px;background:rgba(var(--v-theme-on-surface),0.2);"}})
                for _pf, _cnt in sorted(_prefix_counter.items(), key=lambda x: -x[1])[:8]:
                    _path_chips.append(_fchip(f"{_pf} ({_cnt})", "path", _pf, _cur_path == _pf, "deep-purple"))
            if _has_filter:
                filter_chips.append({
                    "component": "VBtn",
                    "props": {"size": "x-small", "class": "text-none mr-1 mb-1", "variant": "flat",
                              "color": "error", "prepend-icon": "mdi-filter-off"},
                    "text": "清除筛选",
                    "events": {"click": {"api": clear_emby_api, "method": "get"}},
                })
            # 路径按钮数量多时折叠，避免把右侧搜索框挤到下一行；当前选中的路径始终外显
            _MAX_PATH_CHIPS = 3
            _visible_path_chips: List[dict] = []
            _folded_path_chips: List[dict] = []
            _sep_seen = False
            _cnt_path = 0
            for _pc in _path_chips:
                if "events" not in _pc:
                    # 分隔线：仅在后面确实有外显路径按钮时才加
                    if not _sep_seen:
                        _visible_path_chips.append(_pc)
                        _sep_seen = True
                    continue
                _is_cur = _cur_path and _cur_path in json.dumps(_pc, ensure_ascii=False)
                if _cnt_path < _MAX_PATH_CHIPS or _is_cur:
                    _visible_path_chips.append(_pc)
                else:
                    _folded_path_chips.append(_pc)
                _cnt_path += 1
            if not any("events" in _pc for _pc in _visible_path_chips):
                # 没有外显路径按钮时去掉悬空分隔线
                _visible_path_chips = []
            if _folded_path_chips:
                _folded_path_chips.insert(0, {
                    "component": "div", "props": {"class": "text-caption text-medium-emphasis mr-1"},
                    "text": f"更多路径（{len(_folded_path_chips)}）:",
                })
                filter_chips.append({
                    "component": "VMenu",
                    "props": {"location": "bottom start"},
                    "slots": {"activator": [{
                        "component": "VBtn",
                        "props": {"size": "x-small", "variant": "tonal", "color": "grey-darken-1",
                                  "class": "text-none mr-1 mb-1", "prepend-icon": "mdi-dots-horizontal"},
                        "text": f"更多路径 {len(_folded_path_chips)}",
                    }], "default": [{
                        "component": "VCard",
                        "props": {"class": "pa-2", "style": "max-width: 420px;"},
                        "content": [{"component": "div", "props": {"class": "d-flex flex-wrap"}, "content": _folded_path_chips}],
                    }]},
                })
            filter_chips.extend(_visible_path_chips)

            page.append({
                "component": "div", "props": {"class": "text-caption text-medium-emphasis mb-1"},
                "text": f"Emby 共 {len(emby_watched)} 个（已看 {watched_count} / 久不看 {unwatched_count}）"
                        + (f"，筛选后 {len(emby_filtered)} 个" if _has_filter else ""),
            })
            page.append({
                "component": "div", "props": {"class": "d-flex flex-wrap align-center mb-2"},
                "content": [
                    {"component": "VIcon", "props": {"icon": "mdi-filter-variant", "size": "small", "color": "purple", "class": "mr-1"}},
                    *filter_chips,
                ],
            })
            rows = self._emby_watched_rows(
                emby_filtered, selected, toggle_api, delete_api,
                search_api=f"plugin/MediaGarbageCleaner/search_emby?apikey={api_token}",
            )
            # 关键词搜索框：固定在标题行最右侧，路径芯片过多时折叠，搜索框永不被挤走。
            # PageRender 只能绑定静态 events、无法读取输入框内容（前端实现是
            # v-bind 静态 props + v-on 静态 events），所以用原生 input + 内联脚本：
            # 搜索接口用 apikey 查询参数鉴权（不用 fetch 的默认无鉴权请求），
            # 写入关键词后点击隐藏的 VBtn 触发 PageRender 的 action → 重新拉取页面数据。
            import html as _html_mod
            _kw_val = _html_mod.escape(str(self._emby_search or ""), quote=True)
            _search_api = f"plugin/MediaGarbageCleaner/search_emby?apikey={api_token}"
            # 基址推导 + 请求发送合并成一个自执行函数，任何入口（输入/回车/按钮）
            # 都先确保基址就绪，避免「直接点搜索按钮时 __mgcBase 未定义」导致请求地址错误。
            # 基址取当前页面路径里 plugin 之前的部分 + /api/v1/，兼容部署在子路径。
            _js_call = (
                "(function(k){"
                "if(!window.__mgcBase){"
                "var p=location.pathname,i=p.lastIndexOf('/plugin');"
                "window.__mgcBase=(i>=0?p.substring(0,i):'')+'/api/v1/';"
                "}"
                "var url=window.__mgcBase+'" + _search_api + "&keyword='+encodeURIComponent(k||'');"
                "var x=new XMLHttpRequest();x.open('GET',url,true);"
                "var f=function(){var b=document.getElementById('mgc-emby-go');if(b)b.click();};"
                "x.onload=f;x.onerror=f;x.send();"
                "})(%s);"
            )
            _go_js = _js_call % "document.getElementById('mgc-emby-kw').value"
            _input_js = ("clearTimeout(window.__mgcT);var s=this;"
                         "window.__mgcT=setTimeout(function(){" + (_js_call % "s.value") + "},700);")
            _search_html = (
                '<div style="display:flex;align-items:center;gap:6px;white-space:nowrap;">'
                '<input id="mgc-emby-kw" type="text" placeholder="搜索标题/路径" '
                'value="' + _kw_val + '" '
                'style="height:30px;padding:0 8px;border:1px solid rgba(128,128,128,.45);'
                'border-radius:4px;font-size:13px;width:150px;background:transparent;color:inherit;outline:none;" '
                'oninput="' + _input_js + '" '
                'onkeydown="if(event.key===\'Enter\'){event.preventDefault();' + _go_js + '}">'
                '<button type="button" onclick="' + _go_js + '" '
                'style="height:30px;padding:0 10px;border-radius:4px;'
                'border:1px solid rgba(128,128,128,.45);background:rgba(128,128,128,.12);'
                'color:inherit;font-size:13px;cursor:pointer;white-space:nowrap;">搜索</button></div>'
            )
            _search_box = {"component": "div", "html": _search_html}
            # 隐藏按钮：被上面的脚本点击后走 refresh 接口，触发 PageRender 重载页面数据
            _refresh_probe = {
                "component": "VBtn",
                "props": {"id": "mgc-emby-go", "style": "display:none", "size": "x-small"},
                "text": "",
                "events": {"click": {"api": refresh_api, "method": "get"}},
            }
            page.append(_refresh_probe)
            page.append(self._section_card("Emby已看/久不看（媒体服务器联动）", "mdi-eye-check-outline", "purple", len(emby_filtered), rows,
                                           header_actions=cat_sel("w"), grid=True, right_fixed=_search_box))

        # 占位区：无垃圾时分两种情况，必须给用户明确反馈
        if not has_results:
            if results.get("summary"):
                icon, tone = "mdi-check-circle", "success"
                main_text = "扫描完成：未发现可清理项"
                sub_text = f"已检查 {len(stat_defs)} 类，媒体库与下载目录当前干净，无需处理"
            else:
                icon, tone = "mdi-magnify-scan", "grey"
                main_text = "尚未扫描"
                sub_text = "点击「开始扫描」按钮生成清理报告"
            page.append({
                "component": "VCard", "props": {"variant": "outlined", "class": "mb-4"},
                "content": [{
                    "component": "VCardText", "props": {"class": "text-center py-8"},
                    "content": [
                        {"component": "VIcon", "props": {"size": "48", "color": tone, "class": "mb-2"}, "text": icon},
                        {"component": "div", "props": {"class": "text-subtitle-1 mt-2"}, "text": main_text},
                        {"component": "div", "props": {"class": "text-body-2 text-medium-emphasis mt-1"}, "text": sub_text},
                    ],
                }],
            })

        return page

    def get_service(self) -> List[Dict[str, Any]]:
        """返回插件后台定时服务列表。

        主链路是文件系统事件（在 init_plugin 里启动的监听线程，实时捕捉删除）；
        这里的定时服务只做「轮询兜底补齐」，按 dir_watch_interval 间隔（默认一天）
        全量比对一次快照，补上事件模式可能漏掉的删除（如监听期间服务重启、
        事件丢失、或系统不支持事件监听时的降级运行）。
        """
        if not (self._enabled and self._dir_watch_enabled):
            return []
        return [{
            "id": "MediaGarbageCleanerDirWatch",
            "name": "媒体库删除联动（每日兜底补齐）",
            "trigger": "interval",
            "func": self._dir_watch_tick,
            "kwargs": {"minutes": self._dir_watch_interval},
        }]

    def stop_service(self) -> None:
        """停止插件后台服务并释放资源。"""
        # 先停事件监听线程，避免重载/禁用后线程残留持续触发清理
        try:
            self._dir_watch_stop_thread()
        except Exception:
            pass
        try:
            self._scan_results = {}
        except Exception:
            pass

    # ==================== 媒体库目录监听（删除联动） ====================

    def _dir_watch_start(self) -> bool:
        """启动文件系统事件监听线程（实时捕捉媒体库文件删除）。

        用 watchfiles（底层 inotify）监听媒体库目录，捕获 deleted 事件后立即
        回溯整理记录清理源文件。相比轮询是零扫描开销、实时响应。

        失败时返回 False，由调用方降级为「仅轮询兜底」模式，不会影响插件其它功能。
        """
        if not (self._enabled and self._dir_watch_enabled and self._dir_watch_use_event):
            return False
        try:
            import threading
            from watchfiles import watch, Change
        except Exception as e:  # noqa: BLE001
            logger.warning(f"[资源清理] 事件监听库不可用，退回轮询模式: {e}")
            return False

        lib_dirs = [d for d in self._get_library_dirs() if os.path.isdir(d)]
        if not lib_dirs:
            logger.info("[资源清理] 无可用媒体库目录，事件监听未启动")
            return False

        stop_event = threading.Event()
        self._dir_watch_stop = stop_event

        # 事件批次聚合：一次删除操作（如删整季）会连续产生大量事件，
        # 先收集一小段时间再统一处理，避免逐条查库、也便于做批量离线判断。
        pending_lock = threading.Lock()
        pending: set = set()
        # 单批删除数量上限：超过视为异常（挂载异常/大批量误操作），跳过并告警
        batch_limit = 2000

        def _consumer():
            """消费线程：把收集到的删除路径批量交给清理逻辑。"""
            while not stop_event.is_set():
                stop_event.wait(3)
                with pending_lock:
                    if not pending:
                        continue
                    batch = set(pending)
                    pending.clear()
                if len(batch) > batch_limit:
                    logger.warning(
                        f"[资源清理] 事件监听单批删除 {len(batch)} 个超过上限 {batch_limit}，"
                        f"判定为异常批量操作或挂载故障，本轮跳过"
                    )
                    continue
                try:
                    self._dir_watch_handle_deleted(batch)
                except Exception as e:  # noqa: BLE001
                    logger.error(f"[资源清理] 事件删除处理失败: {e}")

        def _watcher():
            """监听线程：长期阻塞在 watch() 上，收集删除事件。"""
            try:
                for changes in watch(*lib_dirs, stop_event=stop_event,
                                     debounce=800, raise_interrupt=False,
                                     recursive=True, ignore_permission_denied=True):
                    with pending_lock:
                        for change, path in changes:
                            if change == Change.deleted:
                                pending.add(path)
            except Exception as e:  # noqa: BLE001
                logger.error(f"[资源清理] 事件监听线程退出: {e}")

        try:
            consumer = threading.Thread(target=_consumer, name="MGC-DirWatchConsumer", daemon=True)
            consumer.start()
            self._dir_watcher = threading.Thread(target=_watcher, name="MGC-DirWatch", daemon=True)
            self._dir_watcher.start()
            logger.info(f"[资源清理] 事件监听已启动，监控 {len(lib_dirs)} 个媒体库目录（实时捕捉删除）")
            return True
        except Exception as e:  # noqa: BLE001
            logger.warning(f"[资源清理] 事件监听启动失败，退回轮询模式: {e}")
            try:
                stop_event.set()
            except Exception:
                pass
            self._dir_watcher = None
            self._dir_watch_stop = None
            return False

    def _dir_watch_stop_thread(self) -> None:
        """停止事件监听线程（重载/禁用插件时调用，避免线程泄漏）。"""
        try:
            if self._dir_watch_stop:
                self._dir_watch_stop.set()
        except Exception:
            pass
        self._dir_watch_stop = None
        self._dir_watcher = None

    def _dir_watch_handle_deleted(self, paths: set) -> dict:
        """处理事件监听捕获到的删除路径，回溯整理记录清理源文件。

        与轮询版本的差别：这里输入的是「确切的删除路径集合」，不需要全盘比对，
        直接拿这些路径去匹配整理记录的媒体库侧路径即可。

        处理规则：
        - 路径已重新出现（洗版重建）→ 跳过；
        - 路径本身是整理记录的目标 → 直接处理它；
        - 路径是目录（整季/整剧被删）→ 处理该目录下所有已不存在的记录目标；
        - 保留路径、排除目录、保护名称一律跳过。
        """
        out = {"removed": 0, "cleaned": 0, "skipped": 0}
        if not paths:
            return out
        # 媒体库根必须仍可访问，否则判定为挂载掉线，全部跳过
        alive_roots = [d for d in self._get_library_dirs() if os.path.isdir(d)]
        if not alive_roots:
            logger.warning("[资源清理] 事件删除处理：媒体库根不可访问，疑似挂载掉线，跳过本轮")
            return out

        # 一次性取出全部整理记录的媒体库侧路径，避免逐个查库
        dest_map: Dict[str, Any] = {}
        try:
            from app.db import ScopedSession
            from app.db.models.transferhistory import TransferHistory
            db = ScopedSession()
            try:
                for rec in db.query(TransferHistory).filter(TransferHistory.dest.isnot(None)).all():
                    for dp in self._history_dest_paths(rec):
                        dest_map.setdefault(dp, rec.download_hash)
            finally:
                db.close()
        except Exception as e:  # noqa: BLE001
            logger.warning(f"[资源清理] 事件删除处理读取整理记录失败: {e}")
            return out

        candidates: List[str] = []
        for raw in paths:
            p = os.path.normpath(str(raw))
            if self._is_reserved(p) or self._is_excluded(p):
                out["skipped"] += 1
                continue
            # 精确命中记录目标
            if p in dest_map:
                if os.path.exists(p) or os.path.islink(p):
                    continue  # 已重建，跳过
                candidates.append(p)
                continue
            # 目录被删：处理其下所有已消失的记录目标
            prefix = p + os.sep
            for dp in dest_map:
                if dp.startswith(prefix) and not (os.path.exists(dp) or os.path.islink(dp)):
                    candidates.append(dp)

        for media_path in dict.fromkeys(candidates):
            out["removed"] += 1
            try:
                result = self._cleanup_after_delete(media_path, "dir_event_deleted")
                if result.get("protected"):
                    continue
                acted = (result.get("source_file_cleaned") or result.get("scrap_cleaned")
                         or result.get("history_cleaned") or result.get("dirs_cleaned"))
                if acted:
                    out["cleaned"] += 1
                    self._dir_watch_events += 1
                    logger.info(
                        f"[资源清理] 事件监听清理完成: {os.path.basename(media_path)} "
                        f"源文件 {result.get('source_file_cleaned', 0)} 个，"
                        f"整理记录 {result.get('history_cleaned', 0)} 条"
                    )
                    self._notify_result(
                        "媒体库删除联动完成",
                        f"检测到媒体库文件被删除: {os.path.basename(media_path)}",
                        linked_cleanup=result, size=result.get("source_size", 0) or 0)
            except Exception as e:  # noqa: BLE001
                logger.error(f"[资源清理] 事件监听清理失败 {media_path}: {e}")
        return out

    def _dir_watch_tick(self, minutes: int = 0, **kwargs):
        """定时入口：执行一次媒体库目录比对。

        由 get_service 按间隔调度，kwargs 里的 minutes 仅为声明参数，此处忽略。
        """
        try:
            self._dir_watch_scan()
        except Exception as e:  # noqa: BLE001
            logger.error(f"[资源清理] 目录监听执行失败: {e}")

    def _dir_watch_scan(self) -> dict:
        """比对媒体库快照，发现文件消失即联动清理对应源文件。

        原理：媒体库里的文件（软链/硬链/实体）被删除时——无论是 Emby 删条目、
        文件管理器手动删、还是其它工具删——磁盘上就少了一个文件。这里维护一份
        「上次看到的文件清单」，本次比对少掉的文件就是被删除的，再顺着整理记录
        回溯到下载源文件，做一对一清理。不依赖任何媒体服务器配置。

        安全机制：
        1. 首轮只建立基线（除非开启 dir_watch_full），避免一上线就把历史删除
           记录全部当成新删除，成批清掉源文件。
        2. 整盘离线保护：某个媒体库根下文件数骤降（>=90% 且样本>=10）时判定为
           挂载掉线，本轮整组跳过并告警，防止网盘/磁盘离线导致误删源文件。
        3. 删除前复核：该媒体库路径仍然不存在，且源文件仍存在，才执行清理。
        4. 保留路径、排除目录、保护名称一律跳过。
        5. 只处理带整理记录的路径（无记录无从回溯，不动）。

        返回统计：{"added","removed","cleaned","skipped","offline_roots"}。
        """
        out = {"checked": 0, "removed": 0, "cleaned": 0, "skipped": 0,
               "offline_roots": [], "baseline_created": False}
        if not (self._enabled and self._dir_watch_enabled):
            return out

        lib_dirs = [d for d in self._get_library_dirs() if os.path.isdir(d)]
        if not lib_dirs:
            return out

        # 本次快照：{媒体库根: [相对路径...]}，只收视频与 strm，避免把海报字幕当媒体
        video_exts = (self._video_exts or set()) | {".strm"}
        current: Dict[str, List[str]] = {}
        for lib in lib_dirs:
            files: List[str] = []
            try:
                for root, dirs, names in os.walk(lib):
                    if self._is_excluded(root) or self._is_reserved(root):
                        dirs[:] = []
                        continue
                    for name in names:
                        if self._name_protected(name):
                            continue
                        if os.path.splitext(name)[1].lower() not in video_exts:
                            continue
                        files.append(os.path.relpath(os.path.join(root, name), lib))
            except Exception as e:  # noqa: BLE001
                logger.warning(f"[资源清理] 目录监听遍历失败 {lib}: {e}")
            current[lib] = files
            out["checked"] += len(files)

        baseline: Dict[str, List[str]] = dict(self._dir_baseline or {})

        # 首轮：只建基线，不清理（历史遗留删除不在本次处理范围）
        if not baseline:
            self._dir_baseline = current
            self.save_data("dir_baseline", current)
            out["baseline_created"] = True
            logger.info(f"[资源清理] 目录监听已建立基线：{sum(len(v) for v in current.values())} 个媒体文件")
            if not self._dir_watch_full:
                return out
            # 全量模式：没有基线可比的场景下无法判断"新删除"，直接返回基线
            return out

        # 整盘离线保护：某个库文件数骤降即判为挂载离线，整组跳过
        offline: set = set()
        for lib, old_list in baseline.items():
            new_list = current.get(lib, [])
            old_cnt, new_cnt = len(old_list), len(new_list)
            if old_cnt >= 10 and new_cnt / max(old_cnt, 1) <= 0.1:
                offline.add(lib)
                out["offline_roots"].append(lib)
                logger.warning(
                    f"[资源清理] 目录监听：{lib} 文件数 {old_cnt}→{new_cnt}，"
                    f"判定为挂载离线而非删除，本轮跳过该库"
                )

        # 逐个找出消失的文件
        for lib, old_list in baseline.items():
            if lib in offline:
                continue
            new_set = set(current.get(lib, []))
            for rel in old_list:
                if rel in new_set:
                    continue
                media_path = os.path.join(lib, rel)
                # 复核：确实已不存在（可能是同名替换或短暂不可见）
                if os.path.exists(media_path) or os.path.islink(media_path):
                    continue
                if self._is_reserved(media_path) or self._is_excluded(media_path):
                    out["skipped"] += 1
                    continue
                # 只有存在整理记录才值得回溯，否则无从知道源文件在哪
                if self._is_path_in_transfer_history(media_path) is not None:
                    out["skipped"] += 1
                    continue
                out["removed"] += 1
                try:
                    # 复用统一联动：删源文件 + 刮削 + 整理记录 + 空目录
                    result = self._cleanup_after_delete(media_path, "dir_watch_deleted")
                    if result.get("protected"):
                        logger.info(f"[资源清理] 目录监听：{media_path} 在保护期内，已跳过")
                        continue
                    acted = (result.get("source_file_cleaned") or result.get("scrap_cleaned")
                             or result.get("history_cleaned") or result.get("dirs_cleaned"))
                    if acted:
                        out["cleaned"] += 1
                        logger.info(
                            f"[资源清理] 目录监听清理完成: {os.path.basename(media_path)} "
                            f"源文件 {result.get('source_file_cleaned', 0)} 个，"
                            f"整理记录 {result.get('history_cleaned', 0)} 条"
                        )
                        self._notify_result(
                            "媒体库删除联动完成",
                            f"检测到媒体库文件被删除: {os.path.basename(media_path)}",
                            linked_cleanup=result, size=result.get("source_size", 0) or 0)
                except Exception as e:  # noqa: BLE001
                    logger.error(f"[资源清理] 目录监听清理失败 {media_path}: {e}")

        # 更新基线
        self._dir_baseline = current
        self.save_data("dir_baseline", current)
        if out["cleaned"]:
            logger.info(f"[资源清理] 目录监听本轮：删除 {out['removed']} 个，联动清理 {out['cleaned']} 个")
        return out

    # ==================== 扫描逻辑 ====================

    def _collect_media_files(self, force_refresh: bool = False) -> Tuple[List[str], List[str], List[str]]:
        """一次遍历收集媒体库与下载目录中的视频文件，供多个扫描分类共用。

        返回 (库内软链, 库内实体, 下载目录实体)。

        一次遍历而非各扫描方法各自遍历：媒体库与下载目录体量通常很大，
        重复遍历会明显拖慢扫描，且各分类各自遍历容易出现口径不一致
        （例如同一遍统计数字不同），导致界面上给出的判断互相矛盾。
        本方法带进程内缓存，同一次扫描只真正遍历一次；
        缓存必须在文件发生实际变更时才失效（见 _scan_all 与删除分支），
        不能无条件每次重算，否则等于没有缓存。

        口径统一约定：
        - 软链只按 realpath 建集合，用于判断下载源是否已被媒体库引用；
        - 实体文件同时按 realpath 和 (st_dev, st_ino) 双键判断，覆盖跨设备硬链接
          与同一设备上的硬链接两种情况；
        - 所有分类都排除保留标记目录（勿删/保种/契约等），保证"给出的信息"与
          "能删的选项"来自同一份范围。
        """
        if not force_refresh and self._media_files_cache is not None:
            return self._media_files_cache
        media_exts = self._video_exts or {
            ".mkv", ".mp4", ".avi", ".ts", ".flv", ".rmvb", ".wmv", ".m4v", ".mpg", ".iso"
        }

        lib_links: List[str] = []
        lib_entities: List[str] = []
        for lib_dir in self._get_library_dirs():
            if not os.path.isdir(lib_dir):
                continue
            try:
                for root, dirs, files in os.walk(lib_dir):
                    if self._is_excluded(root) or self._is_reserved(root):
                        continue
                    dirs[:] = [
                        d for d in dirs
                        if not (self._is_excluded(os.path.join(root, d)) or self._is_reserved(os.path.join(root, d)))
                    ]
                    for name in files:
                        if os.path.splitext(name)[1].lower() not in media_exts:
                            continue
                        filepath = os.path.join(root, name)
                        if os.path.islink(filepath):
                            lib_links.append(filepath)
                        elif os.path.isfile(filepath):
                            lib_entities.append(filepath)
            except Exception as e:
                logger.error(f"遍历媒体库目录出错 ({lib_dir}): {e}")

        dl_entities: List[str] = []
        download_dirs: set = set()
        for d in self._load_dir_configs():
            dp = getattr(d, "download_path", None)
            if dp and str(dp).strip():
                download_dirs.add(str(dp).strip())
        for fallback in ("/media/downloads/BT下载", "/media/downloads"):
            if os.path.isdir(fallback):
                download_dirs.add(fallback)

        for dl_dir in download_dirs:
            if not os.path.isdir(dl_dir):
                continue
            try:
                for root, dirs, files in os.walk(dl_dir):
                    if self._is_excluded(root) or self._is_reserved(root):
                        continue
                    dirs[:] = [
                        d for d in dirs
                        if not (self._is_excluded(os.path.join(root, d)) or self._is_reserved(os.path.join(root, d)))
                    ]
                    for name in files:
                        if os.path.splitext(name)[1].lower() not in media_exts:
                            continue
                        filepath = os.path.join(root, name)
                        if os.path.islink(filepath):
                            continue
                        dl_entities.append(filepath)
            except Exception as e:
                logger.error(f"遍历下载目录出错 ({dl_dir}): {e}")

        result = (lib_links, lib_entities, dl_entities)
        self._media_files_cache = result
        logger.info(
            f"媒体文件遍历完成：库内软链 {len(lib_links)} 个，"
            f"库内实体 {len(lib_entities)} 个，下载目录实体 {len(dl_entities)} 个"
        )
        return result

    def _is_media_dir(self, path: str) -> bool:
        """判断一个媒体库子目录是否是"媒体目录"。

        媒体目录指顶层分类目录下的第一部作品目录，典型特征是至少包含一个
        刮削产物（.nfo/.jpg/.png 等）或视频文件。仅凭"是目录"就判为媒体目录
        会把整棵目录树都当成孤儿候选，数量虚高且不可读。
        """
        if not path or not os.path.isdir(path):
            return False
        try:
            for name in os.listdir(path):
                if name.lower().endswith(".nfo"):
                    return True
                ext = os.path.splitext(name)[1].lower()
                if ext in (".jpg", ".jpeg", ".png", ".webp"):
                    return True
                if ext in self._video_exts or ext in {".mkv", ".mp4", ".avi", ".ts", ".iso"}:
                    return True
        except OSError:
            return False
        return False

    def _build_src_index(self) -> Dict[str, List[str]]:
        """一次性加载 TransferHistory 全部记录，按 dest 目录建立索引。

        孤儿媒体目录可能扫到上百个，逐目录查库代价过高；改为一次取全表后
        在内存按 dest 路径归属做前缀索引，供每个目录反查。

        索引策略：对每条记录取 dest 字段里的路径字符串，逐段去尾生成候选前缀
        （如 /a/b/c 生成 /a、/a/b、/a/b/c），全部映射到 src 路径。查询时先精确
        匹配，未命中再逐级去尾兜底。
        """
        index: Dict[str, List[str]] = {}
        try:
            from app.db import ScopedSession
            from app.db.models.transferhistory import TransferHistory
            db = ScopedSession()
            try:
                rows = db.query(TransferHistory.src, TransferHistory.dest).all()
            finally:
                db.close()
            for src, dest in rows:
                if not src or not dest:
                    continue
                # dest 可能是 JSON 字符串（含 dest_fileitem），从中提取路径
                dest_path = dest
                try:
                    parsed = json.loads(dest)
                    if isinstance(parsed, dict):
                        # 常见结构 {"dest_fileitem": {"path": "..."}}
                        di = parsed.get("dest_fileitem") or {}
                        dest_path = di.get("path") or dest
                except (ValueError, TypeError):
                    pass
                if not isinstance(dest_path, str) or not dest_path:
                    continue
                # 取目录部分做索引键
                d = dest_path
                # 逐级去尾生成候选键：/a/b/c → [/a, /a/b, /a/b/c]
                while d:
                    bucket = index.setdefault(d, [])
                    if src not in bucket:
                        bucket.append(src)
                    d = os.path.dirname(d)
                    if len(d) <= len("/") + 1:  # 到 / 或更短就停
                        break
        except Exception as e:
            logger.warning(f"构建源路径索引失败: {e}")
        logger.info(f"源路径索引构建完成：{len(index)} 个路径键，覆盖 {sum(len(v) for v in index.values())} 条 src")
        return index

    def _lookup_src_from_index(self, dest_dir: str, index: Dict[str, List[str]]) -> List[str]:
        """从 _build_src_index 建好的索引里反查 dest_dir 对应的 src 列表。

        先精确匹配，未命中再逐级去尾（因为 dest_path 可能是 /a/b/c/video.nfo，
        而 dest_dir 是 /a/b/c 或 /a/b/c/video）。
        """
        # 索引在构建时已经为每个 dest 路径登记了全部祖先前缀，
        # 这里只允许精确命中：继续逐级回溯会一路走到 /media/tv、/media 这种
        # 顶层桶，返回的其实是同媒体库里毫无关联的其它文件，误导用户误删判断
        return list(index.get(dest_dir, []))[:5]

    def _lookup_src_for_path(self, dest_dir: str, index: Optional[Dict[str, List[str]]] = None) -> List[str]:
        """按媒体库目录精确反查整理记录里的源文件。"""
        try:
            if index is None:
                index = self._build_src_index()
            return self._lookup_src_from_index(dest_dir, index)
        except Exception as e:
            logger.debug(f"按目录反查源文件失败 ({dest_dir}): {e}")
            return []

    def _lookup_src_for_name(self, base: str, parent: str,
                             index: Optional[Dict[str, List[str]]] = None) -> List[str]:
        """整理记录里没有该目录时，按作品名反查源文件。

        适用形态：
        - 目录名自带年份，如「快乐再出发 (2022)」；
        - 目录名是季目录，如「Season 2」，此时用上级作品名匹配，并尽量按季过滤；
        - 记录已被删除但源文件还在下载目录，退回下载目录按文件名匹配。
        """
        try:
            if index is None:
                index = self._build_src_index()
            base = (base or "").strip()
            parent = (parent or "").strip()
            if not base:
                return []
            season = ""
            m = re.match(r"^(?:Season|S)\s*(\d{1,2})$", base, re.IGNORECASE)
            title = base
            if m:
                season = f"S{int(m.group(1)):02d}"
                title = os.path.basename(parent) if parent else ""
            # 去掉尾部年份与花括号标记，如「作品 (2022) {tmdbid=1}」
            title = re.sub(r"\s*[（(]\s*\d{4}\s*[）)].*$", "", title).strip()
            title = re.sub(r"\s*\{[^}]*\}\s*$", "", title).strip()
            if len(title) < 2:
                return []
            key = title.lower()

            hits: List[str] = []
            seen = set()

            def _add(path: str) -> bool:
                if not path or path in seen:
                    return False
                seen.add(path)
                hits.append(path)
                return len(hits) >= 5

            matched: List[str] = []
            for srcs in index.values():
                for src in srcs:
                    name = os.path.basename(src).lower()
                    folder = os.path.basename(os.path.dirname(src)).lower()
                    if key in name or key in folder:
                        matched.append(src)
            # 季目录命中时优先保留带对应季标记的源文件
            if season:
                season_pat = re.compile(rf"(?:^|[^a-z0-9]){season.lower()}(?:[^0-9]|$)|season[ ._-]?{int(season[1:])}")
                filtered = [x for x in matched if season_pat.search(x.lower())]
                if filtered:
                    matched = filtered
            for src in matched:
                if _add(src):
                    return hits

            # 整理记录里查不到时，退回下载目录看源文件是否还在
            if len(key) >= 3:
                try:
                    _, _, dl_entities = self._collect_media_files()
                except Exception:
                    dl_entities = []
                for path in dl_entities:
                    if key in os.path.basename(path).lower():
                        if _add(path):
                            break
            return hits
        except Exception as e:
            logger.debug(f"按名称反查源文件失败 ({base}): {e}")
            return []

    def _scan_one_orphan_dir(self, root: str, video_exts,
                            src_index: Dict[str, List[str]]) -> Dict[str, Any]:
        """单个孤儿媒体目录的明细收集：文件清单 + 类型分布 + 对应源文件。

        明细是用户敢不敢删的依据，宁可慢一点也要给全：
        - files：目录下所有文件的相对路径/扩展名/大小/是否软链；
        - src_paths：先从整理记录按目录精确反查，查不到再按作品名模糊匹配，
          再查不到就退回下载目录看源文件是否还在。
        """
        all_files: List[Dict[str, Any]] = []
        total_size = 0
        for sub_root, _sub_dirs, sub_files in os.walk(root):
            for f in sub_files:
                fp = os.path.join(sub_root, f)
                ext = os.path.splitext(f)[1].lower() or "(无扩展名)"
                is_link = os.path.islink(fp)
                link_target = ""
                link_broken = False
                if is_link:
                    try:
                        link_target = os.readlink(fp)
                    except OSError:
                        link_target = ""
                    link_broken = not os.path.exists(fp)
                try:
                    fsize = 0 if is_link else os.path.getsize(fp)
                except OSError:
                    fsize = 0
                if not is_link:
                    total_size += fsize
                all_files.append({
                    "name": f,
                    "rel_path": os.path.relpath(fp, root),
                    "ext": ext,
                    "size": fsize,
                    "is_link": is_link,
                    "link_target": link_target,
                    "link_broken": link_broken,
                })
        ext_counter: Dict[str, int] = {}
        for f in all_files:
            ext_counter[f["ext"]] = ext_counter.get(f["ext"], 0) + 1
        type_summary = "、".join(
            f"{e.lstrip('.')}×{c}" for e, c in
            sorted(ext_counter.items(), key=lambda x: -x[1])
        )
        all_files.sort(key=lambda x: x["rel_path"])

        src_hits = self._lookup_src_for_path(root, src_index)
        if not src_hits:
            parent = os.path.dirname(root)
            src_hits = self._lookup_src_for_name(os.path.basename(root), parent, src_index)

        link_count = sum(1 for f in all_files if f.get("is_link"))
        broken_link_count = sum(1 for f in all_files if f.get("link_broken"))

        return {
            "path": root,
            "size": total_size,
            "file_count": len(all_files),
            "files": all_files,
            "file_types": type_summary,
            "link_count": link_count,
            "broken_link_count": broken_link_count,
            "media_dir": os.path.basename(root),
            "item_type": "orphan_media_dir",
            "safe_reason": "目录内仅有刮削元数据，无任何视频或有效链接",
            "src_paths": src_hits[:5],
        }

    def _scan_library_entity_scan(self) -> List[Dict[str, Any]]:
        """扫描媒体库中的实体视频文件（非软链，真占库空间）。

        正常整理链路是软链接模式，媒体库文件本身只有几百字节。实体文件意味着
        这批资源是拷贝或直落进库的，不走下载器更新链路——新集不会自动进来。
        因此这一类是"信息为主"：用户需要据此决定是保留、还是删除后重新整理成软链。
        列入候选不代表默认要删，只是让占比最大的一块空间变得可见可控。
        """
        if not self._scan_library_entity:
            return []
        _, lib_entities, _ = self._collect_media_files()
        found: List[Dict[str, Any]] = []
        for p in lib_entities:
            try:
                st = os.stat(p)
            except OSError:
                continue
            found.append({
                "path": p,
                "size": st.st_size,
                "mtime": st.st_mtime,
                "media_dir": os.path.basename(os.path.dirname(p)),
                "category": os.path.basename(os.path.dirname(os.path.dirname(p))),
                "item_type": "library_entity",
            })
        # 大的在前：实体文件通常集中在一类内容里，按体积排最能暴露空间去向
        found.sort(key=lambda x: x.get("size", 0), reverse=True)
        return found

    def _scan_download_duplicate_of_entity(self) -> List[Dict[str, Any]]:
        """扫描下载目录中"媒体库已有实体副本"的源文件。

        判断下载目录与媒体库是否一一对应时，这类文件是最容易被误删的：
        它们不是断链（媒体库里有内容），但媒体库那份是实体拷贝而非指向下载源的软链，
        所以"软链目标引用"检查查不到它们，会被误当成"未整理资源"。
        真实情况是内容两份都在，删下载源不会丢失任何内容——但必须先把这个前提
        写进条目里，否则用户无法判断该不该删。

        排除条件：媒体库那份是软链且指向此源文件的，不算冗余（那是正常整理结果）。
        """
        if not self._scan_download_dup:
            return []
        lib_links, lib_entities, dl_entities = self._collect_media_files()

        # 媒体库实体内容：realpath + inode 双键
        entity_real = set()
        entity_ino = set()
        for p in lib_entities:
            try:
                entity_real.add(os.path.normpath(os.path.realpath(p)))
                st = os.stat(p)
                entity_ino.add((st.st_dev, st.st_ino))
            except OSError:
                continue

        # 下载源被媒体库软链正常引用的，不算冗余
        link_real = set()
        for p in lib_links:
            try:
                link_real.add(os.path.normpath(os.path.realpath(p)))
            except OSError:
                continue

        found: List[Dict[str, Any]] = []
        for p in dl_entities:
            try:
                st = os.stat(p)
            except OSError:
                continue
            rp = os.path.normpath(os.path.realpath(p))
            if rp in link_real:
                continue
            if rp in entity_real or (st.st_dev, st.st_ino) in entity_ino:
                found.append({
                    "path": p,
                    "size": st.st_size,
                    "mtime": st.st_mtime,
                    "parent": os.path.basename(os.path.dirname(p)),
                    "item_type": "download_duplicate_of_entity",
                    "safe_reason": "媒体库已有独立实体副本，删除下载源不会丢失内容",
                })
        found.sort(key=lambda x: x.get("size", 0), reverse=True)
        return found

    def _scan_zero_byte_scan(self) -> List[Dict[str, Any]]:
        """扫描下载目录中的零字节媒体文件（下载中断或未完成的残留）。

        这类文件 0 字节、不含任何内容，也没有数据库 ID 可识别，
        是唯一可以无条件删除的媒体类垃圾。单独成类而不是混入未整理资源：
        未整理资源里绝大多数是有效正片，混在一起会让删除选项变得不清晰。
        """
        if not self._scan_zero_byte:
            return []
        _, _, dl_entities = self._collect_media_files()
        found: List[Dict[str, Any]] = []
        for p in dl_entities:
            try:
                st = os.stat(p)
            except OSError:
                continue
            if st.st_size != 0:
                continue
            found.append({
                "path": p,
                "size": 0,
                "mtime": st.st_mtime,
                "parent": os.path.basename(os.path.dirname(p)),
                "item_type": "zero_byte",
                "safe_reason": "零字节文件，不含任何内容",
            })
        found.sort(key=lambda x: x.get("mtime", 0))
        return found

    def _scan_orphan_media_dir_scan(self) -> List[Dict[str, Any]]:
        """扫描媒体库中只剩刮削元数据、无任何视频或链接的媒体目录。

        来源场景：源文件被清理后，媒体库里留下 tvshow.nfo / poster.jpg / S01E01.nfo
        一整套刮削产物，但对应视频已经不存在。这类目录在库中占着条目、
        播放时必然失败，是"断链"的目录级形态——文件级扫描只能查到单个断链，
        查不到这种整目录只剩元数据的情况。

        判定要求三项同时满足，缺一即不算，避免误伤正常的媒体目录：
        1) 是媒体目录（含 .nfo 或刮削图片）；
        2) 目录内递归无任何视频实体文件；
        3) 目录内递归无任何有效软链（软链目标存在）。
        """
        if not self._scan_orphan_media_dir:
            return []
        video_exts = self._video_exts or {".mkv", ".mp4", ".avi", ".ts", ".iso", ".m4v", ".mpg"}

        found: List[Dict[str, Any]] = []
        # 一次建索引供所有孤儿目录复用，避免逐目录查库
        src_index = self._build_src_index()
        for lib_dir in self._get_library_dirs():
            if not os.path.isdir(lib_dir):
                continue
            for root, dirs, files in os.walk(lib_dir):
                if root == lib_dir:
                    continue
                if self._is_excluded(root) or self._is_reserved(root):
                    continue
                # @eaDir 是群晖生成的缩略图目录、点开头是隐藏目录，
                # 里面全是 NAS 生成的 jpg，被判成"只剩元数据"是假孤儿。
                # 任一层命中都要排除，否则 @eaDir/xxx.gif 这类子目录仍会被当成孤儿
                parts = root.split(os.sep)
                if any(part.startswith(".") for part in parts if part):
                    continue
                if "@eaDir" in parts:
                    continue
                if not self._is_media_dir(root):
                    continue
                # 自身有视频文件则不是孤儿
                has_video = any(
                    os.path.splitext(f)[1].lower() in video_exts
                    for f in files
                    if not os.path.islink(os.path.join(root, f))
                )
                if has_video:
                    continue
                # 递归检查子目录：任一有效视频或有效软链即不算孤儿
                has_valid_media = False
                for sub_root, _sub_dirs, sub_files in os.walk(root):
                    for f in sub_files:
                        fp = os.path.join(sub_root, f)
                        if os.path.islink(fp):
                            if os.path.exists(fp):
                                has_valid_media = True
                                break
                        elif os.path.splitext(f)[1].lower() in video_exts and os.path.isfile(fp):
                            has_valid_media = True
                            break
                    if has_valid_media:
                        break
                if has_valid_media:
                    continue
                # 单项收集独立兜底：单个目录出错只跳过该项，不能中断整个媒体库遍历
                try:
                    found.append(self._scan_one_orphan_dir(root, video_exts, src_index))
                except Exception as e:
                    logger.warning(f"孤儿媒体目录单项处理失败，已跳过: {root} - {e}")
            logger.info(f"媒体库 {lib_dir} 孤儿目录扫描完成：命中 {len(found)} 个")
        logger.info(f"孤儿媒体目录扫描完成：合计命中 {len(found)} 个")

        def _mtime(path: str) -> float:
            try:
                return os.path.getmtime(path) if os.path.isdir(path) else 0
            except OSError:
                return 0

        found.sort(key=lambda x: _mtime(x["path"]))
        return found

    # ==================== Emby 观看联动扫描 ====================

    def _get_emby_instance(self):
        """获取配置的 Emby 媒体服务器实例。

        通过 MediaServerHelper 按名称取类型为 emby 的服务实例；
        未配置服务器名时回退到第一个启用的 Emby 服务器。
        返回 (instance, name)；找不到时返回 (None, "")。
        """
        try:
            from app.helper.mediaserver import MediaServerHelper
            helper = MediaServerHelper()
            name = (self._emby_server_name or "").strip()
            services = helper.get_services(type_filter="emby")
            if not services:
                logger.warning("[资源清理] 未找到可用的 Emby 媒体服务器")
                return None, ""
            if name and name in services:
                inst = services[name].instance
                if inst and not inst.is_inactive():
                    return inst, name
                logger.warning(f"[资源清理] Emby 服务器 {name} 未连接，尝试其它实例")
            # 回退：第一个已连接的 Emby
            for svc_name, svc in services.items():
                inst = svc.instance
                if inst and not inst.is_inactive():
                    return inst, svc_name
            logger.warning("[资源清理] 没有已连接的 Emby 服务器")
            return None, ""
        except Exception as e:
            logger.error(f"[资源清理] 获取 Emby 实例失败: {e}")
            return None, ""

    def _scan_emby_watched_scan(self) -> List[Dict[str, Any]]:
        """扫描 Emby 媒体库中已看/入库久不看的资源（带封面，供多选删除）。

        注意：方法名带 _scan 后缀，避免与配置布尔字段 _scan_emby_watched 撞名
        （Python 属性查找中实例属性优先于类方法，撞名会把方法遮蔽成 bool，静默失效）。

        判定规则（两个模式，由配置 emby_watched_only 决定）：
        - 只看已看：user_state.played == True 的条目（电影/剧集系列），
          附带最近观看时间供用户判断是否久看。
        - 按入库天数筛未看：未看（played=False）且入库超过 emby_days_unwatched 天。

        返回条目带：item_id、title、year、type(movie/tv)、path（媒体库文件路径）、
        image（封面）、last_played（最近观看）、added（入库时间）、tmdbid。
        """
        if not self._scan_emby_watched:
            return []
        inst, server_name = self._get_emby_instance()
        if not inst:
            return []
        logger.info(f"[资源清理] 开始 Emby 观看联动扫描：服务器 {server_name}")

        found: List[Dict[str, Any]] = []
        try:
            # 遍历媒体服务器媒体库，逐个媒体库取 Movie/Series 条目。
            # get_emby_virtual_folders 返回 {Id, Name, Path}，Id 是虚拟文件夹的 ItemId，
            # 可直接作为 get_items 的 parent。
            libs = inst.get_emby_virtual_folders() if hasattr(inst, "get_emby_virtual_folders") else []
            for lib in libs or []:
                lib_id = lib.get("Id") or lib.get("id") if isinstance(lib, dict) else None
                if not lib_id:
                    continue
                try:
                    items = inst.get_items(parent=lib_id, start_index=0, limit=-1)
                    for item in items or []:
                        if not item:
                            continue
                        itype = str(item.item_type or "").lower()
                        if itype not in ("movie", "series"):
                            continue
                        if itype == "movie" and not self._emby_include_movie:
                            continue
                        if itype == "series" and not self._emby_include_tv:
                            continue
                        user_state = item.user_state
                        played = bool(user_state and user_state.played)
                        last_played = user_state.last_played_date if user_state else None
                        # 判断是否命中
                        if self._emby_watched_only:
                            if not played:
                                continue
                            reason = "已看"
                        else:
                            if played:
                                continue
                            # 入库超过天数未看
                            if not self._emby_days_unwatched or self._emby_days_unwatched <= 0:
                                continue
                            added = self._emby_item_added_date(inst, item.item_id)
                            if not added:
                                continue
                            try:
                                added_dt = datetime.strptime(added[:10], "%Y-%m-%d")
                            except Exception:
                                continue
                            days = (datetime.now() - added_dt).days
                            if days < self._emby_days_unwatched:
                                continue
                            reason = f"入库 {days} 天未看"
                        # 封面图
                        image = self._emby_item_image(inst, item.item_id)
                        path = item.path or ""
                        # 全局排除目录 / 全局保护名称对所有分类生效，Emby 分类同样适用
                        if path and (self._is_excluded(path) or self._is_reserved(path)):
                            continue
                        if self._name_protected(item.title or ""):
                            continue
                        found.append({
                            "item_id": str(item.item_id or ""),
                            "title": item.title or "",
                            "year": item.year,
                            "type": itype,
                            "path": path,
                            "image": image or "",
                            "last_played": last_played or "",
                            "reason": reason,
                            "tmdbid": item.tmdbid,
                            "server": server_name,
                            "item_type": "emby_watched",
                            "safe_reason": reason,
                        })
                except Exception as e:
                    logger.warning(f"[资源清理] 媒体库 {lib_id} Emby 扫描失败，已跳过: {e}")
        except Exception as e:
            logger.error(f"[资源清理] Emby 观看联动扫描出错: {e}")
            return []

        # 排序：已看的按最近观看时间倒序（最近看的在前），未看的按入库时间
        found.sort(key=lambda x: (x.get("last_played") or "", x.get("title") or ""), reverse=True)
        logger.info(f"[资源清理] Emby 观看联动扫描完成：命中 {len(found)} 个")
        return found

    @staticmethod
    def _emby_item_image(inst, item_id: str) -> str:
        """获取 Emby 条目的主图（Primary）URL。"""
        try:
            if not item_id:
                return ""
            host = getattr(inst, "_host", "") or ""
            apikey = getattr(inst, "_apikey", "") or ""
            if host and apikey:
                return f"{host}Items/{item_id}/Images/Primary?api_key={apikey}&tag=&maxWidth=200"
        except Exception:
            pass
        return ""

    @staticmethod
    def _emby_item_added_date(inst, item_id: str) -> Optional[str]:
        """获取 Emby 条目的入库时间（DateCreated，ISO 字符串）。"""
        try:
            if not item_id:
                return None
            host = getattr(inst, "_host", "") or ""
            apikey = getattr(inst, "_apikey", "") or ""
            if not host or not apikey:
                return None
            user = getattr(inst, "user", None) or ""
            if not user:
                return None
            url = f"{host}emby/Users/{user}/Items/{item_id}"
            res = RequestUtils(timeout=10).get_res(url, {"api_key": apikey})
            if res and res.status_code == 200:
                return res.json().get("DateCreated")
        except Exception:
            pass
        return None

    def _emby_delete_media_item(self, item_id: str) -> bool:
        """删除 Emby 媒体库条目本体（联动删除开关开启时调用）。"""
        if not self._emby_delete_item or not item_id:
            return False
        try:
            inst, _ = self._get_emby_instance()
            if not inst:
                return False
            host = getattr(inst, "_host", "") or ""
            apikey = getattr(inst, "_apikey", "") or ""
            if not host or not apikey:
                return False
            url = f"{host}emby/Items/{item_id}"
            res = RequestUtils(timeout=15).delete_res(url, params={"api_key": apikey})
            if res and res.status_code in (200, 204):
                logger.info(f"[资源清理] 已删除 Emby 媒体库条目 {item_id}")
                return True
            logger.warning(f"[资源清理] 删除 Emby 媒体库条目 {item_id} 失败（状态 {res.status_code if res else '无响应'}）")
            return False
        except Exception as e:
            logger.warning(f"[资源清理] 删除 Emby 条目异常: {e}")
            return False

    def _scan_all(self) -> dict:
        """执行全量扫描，返回所有垃圾项。

        每个分类独立捕获异常：单个扫描方法失败只降级该分类为空列表，
        不影响其它分类，也不让整次扫描返回 500 导致用户误以为什么都没扫到。
        """
        # 本次扫描重新遍历，缓存必须失效：沿用上一轮的遍历结果会导致
        # 期间新增/删除的文件在候选里状态相反
        self._media_files_cache = None
        # 先遍历一次并预热缓存，各文件类扫描共用这份结果，
        # 避免同一份目录树在一次扫描里被遍历多次
        self._collect_media_files()
        results = {}
        scanners = (
            ("broken_symlinks", self._scan_broken_symlinks),
            ("hardlinks", self._scan_hardlinks),
            ("duplicates", self._scan_duplicates),
            ("empty_dirs", self._scan_empty_dirs),
            ("failed_transfers", self._scan_failed_transfers),
            ("orphan_streams", self._scan_orphan_streams),
            ("untransferred", self._scan_untransferred),
            ("library_entity", self._scan_library_entity_scan),
            ("download_duplicate_of_entity", self._scan_download_duplicate_of_entity),
            ("zero_byte", self._scan_zero_byte_scan),
            ("orphan_media_dir", self._scan_orphan_media_dir_scan),
            ("emby_watched", self._scan_emby_watched_scan),
        )
        for key, fn in scanners:
            try:
                results[key] = fn()
            except Exception as e:
                logger.error(f"扫描分类 {key} 出错，已降级为空列表: {e}")
                results[key] = []
        results["summary"] = {
            "broken_symlinks": len(results["broken_symlinks"]),
            "hardlinks": len(results["hardlinks"]),
            "duplicates": len(results["duplicates"]),
            "empty_dirs": len(results["empty_dirs"]),
            "failed_transfers": len(results["failed_transfers"]),
            "orphan_streams": len(results["orphan_streams"]),
            "untransferred": len(results["untransferred"]),
            "library_entity": len(results["library_entity"]),
            "download_duplicate_of_entity": len(results["download_duplicate_of_entity"]),
            "zero_byte": len(results["zero_byte"]),
            "orphan_media_dir": len(results["orphan_media_dir"]),
            "emby_watched": len(results["emby_watched"]),
            "total": sum(len(results[k]) for k in (
                "broken_symlinks", "hardlinks", "duplicates", "empty_dirs", "failed_transfers",
                "orphan_streams", "untransferred", "library_entity", "download_duplicate_of_entity",
                "zero_byte", "orphan_media_dir", "emby_watched",
            )),
        }
        self._scan_results = results
        # 重新扫描后旧的选中/待确认状态已失效：选中项存的是「分类:序号」，
        # 结果列表一旦变化，同一序号指向的就是另一个文件，必须清空，否则
        # 「删除选中」会删到用户根本没有勾过的新文件。
        self._selected = {}
        self._pending_delete = None
        self._delete_item_confirmed = False
        try:
            self.save_data("scan_results", results)
        except Exception as e:
            logger.warning(f"扫描结果持久化失败（不影响本次页面展示）: {e}")
        return results

    def _get_results(self) -> dict:
        """获取缓存的扫描结果。"""
        return self._scan_results or {
            "broken_symlinks": [], "hardlinks": [], "duplicates": [], "empty_dirs": [], "failed_transfers": [],
            "orphan_streams": [], "untransferred": self._scan_untransferred(), "emby_watched": [],
            "summary": {"broken_symlinks": 0, "hardlinks": 0, "duplicates": 0, "empty_dirs": 0,
                        "failed_transfers": 0, "orphan_streams": 0, "untransferred": 0,
                        "emby_watched": 0, "total": 0},
        }

    def _scan_broken_symlinks(self) -> List[Dict[str, Any]]:
        """扫描媒体库中的断链软链接。

        判定分为两步，兼顾"不漏报"与"不误报"：

        1) 逐条判定：软链目标不存在即记为候选断链。这里不再因为"目标父目录
           不存在"就直接放过——源文件被删后整部作品的目录一起消失，是最常见的
           真断链形态，用父目录存在与否来排除会把这类问题永久掩盖掉。
        2) 整盘离线保护：按源目录（网盘挂载点/下载目录）分组统计，
           若某个源目录下的软链几乎同时全部失效（比例 >= 90% 且样本 >= 10），
           判定为该盘掉线而不是资源被删，整组跳过并写告警日志。
           这样既能在网盘临时离线时避免整库误报，又能报出零星的真实断链。
        """
        # 收集所有已知源目录路径（下载目录 + 网盘目录 + 孤儿扫描源目录）
        source_dirs = set()
        for d in self._load_dir_configs():
            dp = getattr(d, "download_path", None)
            if dp:
                source_dirs.add(str(dp).rstrip("/"))
        for extra in ("/media/downloads", "/media/downloads/网盘"):
            if os.path.isdir(extra):
                source_dirs.add(extra.rstrip("/"))
        source_dirs.update(d.rstrip("/") for d in (self._orphan_scan_source_dirs or []) if d)

        def _root_of(target: str) -> Optional[str]:
            """取目标路径所属的最长源目录（最精确的挂载点/下载根）；无匹配返回 None。"""
            hit = None
            for sd in source_dirs:
                if target == sd or target.startswith(sd + os.sep):
                    if hit is None or len(sd) > len(hit):
                        hit = sd
            return hit

        # 第一步：逐条收集候选断链，并按源目录统计该目录下的软链总数
        candidates: List[Dict[str, Any]] = []
        total_by_root: Dict[str, int] = {}
        broken_by_root: Dict[str, int] = {}

        for lib_dir in self._get_library_dirs():
            if not os.path.isdir(lib_dir):
                continue
            for root, dirs, files in os.walk(lib_dir):
                if self._is_excluded(root) or self._is_reserved(root):
                    continue
                dirs[:] = [d for d in dirs if not (self._is_excluded(os.path.join(root, d)) or self._is_reserved(os.path.join(root, d)))]
                for name in files:
                    if self._name_protected(name):
                        continue
                    filepath = os.path.join(root, name)
                    if not os.path.islink(filepath):
                        continue
                    try:
                        target = os.readlink(filepath)
                    except OSError:
                        continue
                    # 规范化目标路径（可能是相对路径）
                    if not os.path.isabs(target):
                        target = os.path.normpath(os.path.join(os.path.dirname(filepath), target))
                    src_root = _root_of(target)
                    if src_root:
                        total_by_root[src_root] = total_by_root.get(src_root, 0) + 1
                    # 目标存在 = 正常软链，只需计入总数
                    if os.path.exists(target):
                        continue
                    if src_root:
                        broken_by_root[src_root] = broken_by_root.get(src_root, 0) + 1
                    candidates.append({
                        "path": filepath,
                        "target": target,
                        "item_type": "broken_symlink",
                        "source_missing": bool(src_root),
                        "_root": src_root or "",
                    })

        # 第二步：整盘离线保护。某个源目录下软链几乎全灭 → 判定为掉线，整组跳过
        offline_roots: set = set()
        for root_dir, broken_cnt in broken_by_root.items():
            total_cnt = total_by_root.get(root_dir, broken_cnt)
            if total_cnt >= 10 and broken_cnt / total_cnt >= 0.9:
                offline_roots.add(root_dir)
                logger.warning(
                    f"断链扫描：源目录 {root_dir} 下 {broken_cnt}/{total_cnt} 条软链同时失效，"
                    f"判定为网盘/磁盘离线而非资源被删，本组跳过不报"
                )

        broken: List[Dict[str, Any]] = []
        for item in candidates:
            root_dir = item.pop("_root", "")
            if root_dir and root_dir in offline_roots:
                continue
            broken.append(item)

        logger.info(
            f"断链扫描完成：候选 {len(candidates)} 条，"
            f"离线盘跳过 {len(candidates) - len(broken)} 条，最终命中 {len(broken)} 条"
        )
        return broken

    def _scan_hardlinks(self) -> List[Dict[str, Any]]:
        """扫描媒体库中的硬链接。

        普通的、非符号链接的文件，若 ``st_nlink > 1`` 表示同一 inode 在其它位置还有
        至少一条硬链接，删除其中任意一条都不会真正丢失数据（数据仍由其余链接持有）。
        这类硬链常是辅种/整理过程产生的冗余副本，可安全清理。
        """
        found = []
        for lib_dir in self._get_library_dirs():
            if not os.path.isdir(lib_dir):
                continue
            for root, dirs, files in os.walk(lib_dir):
                if self._is_excluded(root) or self._is_reserved(root):
                    continue
                dirs[:] = [d for d in dirs if not (self._is_excluded(os.path.join(root, d)) or self._is_reserved(os.path.join(root, d)))]
                for name in files:
                    if self._name_protected(name):
                        continue
                    filepath = os.path.join(root, name)
                    if os.path.islink(filepath):
                        continue
                    try:
                        st = os.stat(filepath)
                    except OSError:
                        continue
                    if st.st_nlink and st.st_nlink > 1:
                        found.append({
                            "path": filepath,
                            "inode": st.st_ino,
                            "link_count": st.st_nlink,
                            "item_type": "hardlink",
                        })
        return found

    def _content_signature(self, filepath: str, head_tail: int = 65536) -> Optional[str]:
        """计算文件内容签名：头部 + 尾部 + 大小。

        用于重复文件快速聚类：同尺寸文件若头部+尾部+大小一致，极可能内容相同，
        不必对整文件做全量哈希，避免大媒体文件拖垮 IO。失败时返回 None。
        """
        try:
            size = os.path.getsize(filepath)
            h = hashlib.md5()
            with open(filepath, "rb") as f:
                head = f.read(head_tail)
                h.update(head)
                if size > head_tail * 2:
                    f.seek(-head_tail, os.SEEK_END)
                    tail = f.read(head_tail)
                else:
                    f.seek(0, os.SEEK_END)
                    tail = b""
                h.update(tail)
            h.update(str(size).encode())
            return h.hexdigest()
        except OSError:
            return None

    def _scan_duplicates(self) -> List[Dict[str, Any]]:
        """扫描媒体库中的重复文件（内容相同、但各自独立占空间的冗余副本）。

        与硬链接区别：硬链接共享 inode、删一条不丢数据；重复副本是各自独立拷贝，
        占双倍空间。检测分两阶段：
          1) 按字节大小分组，仅同尺寸的候选进入下一阶段（体积差异即非重复）；
          2) 对同尺寸候选用 头部+尾部+大小 的内容签名聚类，签名相同的视为重复组。
        每个重复文件作为独立可删项列出，并标注所属重复组的份数，便于你保留至少一份。

        范围控制：``_dup_only_video`` 为 True 时只纳入视频类资源（占空间的才是真垃圾，
        如 .mkv/.mp4），跳过图片/字幕等小文件（海报、背景图等刮削副本量大但几乎不占空间，
        用户明确不希望它们混入重复清理）。该开关可在插件配置中关闭以覆盖所有类型。
        """
        only_video = self._dup_only_video
        video_exts = self._video_exts or set()

        # 1) 收集所有普通文件（非符号链接），排除硬链接（st_nlink>1 已在硬链接分组处理）
        by_size: Dict[int, List[str]] = defaultdict(list)
        for lib_dir in self._get_library_dirs():
            if not os.path.isdir(lib_dir):
                continue
            for root, dirs, files in os.walk(lib_dir):
                if self._is_excluded(root) or self._is_reserved(root):
                    continue
                dirs[:] = [d for d in dirs if not (self._is_excluded(os.path.join(root, d)) or self._is_reserved(os.path.join(root, d)))]
                for name in files:
                    if self._name_protected(name):
                        continue
                    filepath = os.path.join(root, name)
                    if os.path.islink(filepath):
                        continue
                    if only_video and video_exts:
                        # 仅视频类：扩展名不在视频集合里直接跳过
                        if os.path.splitext(name)[1].lower() not in video_exts:
                            continue
                    try:
                        st = os.stat(filepath)
                    except OSError:
                        continue
                    if st.st_nlink and st.st_nlink > 1:
                        # 硬链接另行处理，避免与重复副本重复计数
                        continue
                    if st.st_size <= 0:
                        continue
                    by_size[st.st_size].append(filepath)

        duplicates: List[Dict[str, Any]] = []
        # 2) 仅对同尺寸的候选组做内容签名聚类
        for size, paths in by_size.items():
            if len(paths) < 2:
                continue
            groups: Dict[str, List[str]] = defaultdict(list)
            for p in paths:
                sig = self._content_signature(p)
                if sig is None:
                    continue
                groups[sig].append(p)
            for sig, members in groups.items():
                if len(members) < 2:
                    continue
                members_sorted = sorted(members)
                for idx, p in enumerate(members_sorted):
                    duplicates.append({
                        "path": p,
                        "size": size,
                        "group_id": sig,
                        "group_count": len(members_sorted),
                        "item_type": "duplicate",
                        "keep": idx == 0,  # 每组第一份默认建议保留
                    })
        return duplicates

    def _scan_empty_dirs(self) -> List[Dict[str, Any]]:
        """扫描媒体库中的空目录。"""
        empty = []
        for lib_dir in self._get_library_dirs():
            if not os.path.isdir(lib_dir):
                continue
            for root, dirs, files in os.walk(lib_dir, topdown=False):
                if self._is_excluded(root) or self._is_reserved(root):
                    continue
                if root == lib_dir:
                    continue
                if self._name_protected(os.path.basename(root)):
                    continue
                # 分类目录（综艺/美剧/国产剧等）即使为空也属正常结构，不计为垃圾
                if os.path.dirname(root) == lib_dir or os.path.basename(root) in {
                    "国漫", "日番", "国产剧", "欧美剧", "日韩剧", "纪录片", "综艺",
                    "儿童", "未分类", "短剧", "网盘资源", "电影", "电视剧", "音乐",
                    "动画电影", "华语电影", "外语电影",
                }:
                    continue
                if not os.listdir(root):
                    empty.append({"path": root, "item_type": "empty_dir"})
        return empty

    def _scan_failed_transfers(self) -> List[Dict[str, Any]]:
        """扫描失败的整理记录。"""
        failed = []
        try:
            from app.db import ScopedSession
            from app.db.models.transferhistory import TransferHistory

            db = ScopedSession()
            try:
                for item in db.query(TransferHistory).filter(
                    TransferHistory.status.is_(False)
                ).limit(1000).all():
                    title = item.title or "未知"
                    if self._name_protected(title):
                        continue
                    failed.append({
                        "id": item.id, "title": title, "year": item.year or "",
                        "src": item.src or "", "dest": item.dest or "", "errmsg": item.errmsg or "",
                        "date": str(item.date) if item.date else "", "item_type": "failed_transfer",
                        "image": item.image or "", "tmdbid": item.tmdbid or 0,
                    })
            finally:
                db.close()
        except Exception as e:
            logger.error(f"扫描失败整理记录出错: {e}")
        return failed

    def _scan_untransferred(self) -> List[Dict[str, Any]]:
        """扫描下载目录中从未被整理过的媒体文件。

        遍历所有配置的下载目录，查找媒体文件（视频/音频），
        检查是否存在成功的 TransferHistory 记录。
        没有记录的 = 从未被整理过的文件，可作为清理候选。
        """
        if not self._untransfer_scan_enabled:
            return []

        # 获取所有下载目录（来自系统目录配置）
        download_dirs = set()
        for d in self._load_dir_configs():
            dp = getattr(d, "download_path", None)
            if dp and str(dp).strip():
                download_dirs.add(str(dp).strip())
        # fallback: 常见下载目录
        for fallback in ["/media/downloads/BT下载", "/media/downloads"]:
            if os.path.isdir(fallback):
                download_dirs.add(fallback)

        if not download_dirs:
            return []

        # 收集所有出现在 TransferHistory 中的文件路径（任何状态：成功/失败）。
        # 只要文件曾在整理记录里出现过，就不是"未整理资源"候选。
        # 这样即使数据库 status 字段类型变化（int/str/enum），也不会误把已整理文件标成垃圾。
        transferred_paths: set = set()
        try:
            from app.db import ScopedSession
            from app.db.models.transferhistory import TransferHistory

            db = ScopedSession()
            try:
                # 按主键游标分页取全量，不设行数上限：limit 上限一旦超过表内记录数，
                # 会被静默丢弃且丢弃范围不确定，被丢掉的已整理文件就会重新变成
                # "未整理"候选，这正是历史上误删事故的同一误判形态。
                page_size = 5000
                offset = 0
                transferred_count = 0
                while True:
                    page = db.query(TransferHistory.src).order_by(
                        TransferHistory.id.asc()
                    ).offset(offset).limit(page_size).all()
                    if not page:
                        break
                    for record in page:
                        if record[0]:
                            transferred_paths.add(os.path.normpath(record[0]))
                    transferred_count += len(page)
                    if len(page) < page_size:
                        break
                    offset += page_size
                logger.info(
                    f"整理记录路径收集完成：表内 {transferred_count} 条，"
                    f"去重后 {len(transferred_paths)} 个唯一源路径"
                )
            finally:
                db.close()
        except Exception as e:
            logger.error(f"查询整理记录出错: {e}")
        # 二次校验：显式统计 status 字段实际存储类型，帮助诊断潜在类型不匹配
        try:
            from app.db import ScopedSession
            from app.db.models.transferhistory import TransferHistory
            db = ScopedSession()
            try:
                type_probe = db.query(
                    TransferHistory.status,
                    TransferHistory.id,
                ).limit(1).first()
                if type_probe is not None:
                    logger.info(
                        f"TransferHistory.status 字段实际类型={type(type_probe[0]).__name__}，"
                        f"值示例={type_probe[0]!r}"
                    )
            finally:
                db.close()
        except Exception:
            pass  # 诊断信息仅辅助，失败不影响主流程

        # 下载器在册文件：仍在做种/下载，无整理记录也不能算垃圾
        active_downloads = self._active_downloader_paths()
        logger.info(
            f"未整理扫描：下载目录 {len(download_dirs)} 个，已整理记录 {len(transferred_paths)} 条，"
            f"下载器在册文件 {len(active_downloads)} 个"
        )

        # 视频/音频扩展名
        media_exts = self._video_exts or {".mkv", ".mp4", ".avi", ".ts", ".flv", ".rmvb", ".wmv", ".m4v", ".mp3", ".flac", ".wav", ".aac"}
        media_exts = media_exts | {".iso", ".bdmv"}

        untransferred: List[Dict[str, Any]] = []
        skipped_reserved = 0
        skipped_active = 0
        for dl_dir in download_dirs:
            if not os.path.isdir(dl_dir):
                continue
            try:
                for root, dirs, files in os.walk(dl_dir):
                    # 跳过排除目录
                    if self._is_excluded(root) or self._is_reserved(root):
                        continue
                    dirs[:] = [d for d in dirs if not (self._is_excluded(os.path.join(root, d)) or self._is_reserved(os.path.join(root, d)))]
                    for name in files:
                        # 跳过非媒体文件
                        ext = os.path.splitext(name)[1].lower()
                        if ext not in media_exts:
                            continue
                        # 跳过保护的名称
                        if self._name_protected(name):
                            continue
                        filepath = os.path.join(root, name)
                        # 跳过符号链接
                        if os.path.islink(filepath):
                            continue
                        # 跳过保留路径（勿删/保种/契约等标记）
                        if self._is_reserved(filepath):
                            skipped_reserved += 1
                            continue
                        # 跳过排除目录/排除关键词
                        if self._is_untransfer_excluded(filepath):
                            continue
                        # 跳过下载器在册文件（仍在做种/下载）
                        if os.path.normpath(filepath) in active_downloads:
                            skipped_active += 1
                            continue
                        # 检查是否已整理
                        if os.path.normpath(filepath) in transferred_paths:
                            continue
                        # 获取文件信息
                        try:
                            st = os.stat(filepath)
                            size = st.st_size
                            mtime = st.st_mtime
                        except OSError:
                            continue
                        # 跳过过小的文件（<1MB，可能是样本/预告）
                        if size < 1024 * 1024:
                            continue
                        untransferred.append({
                            "path": filepath,
                            "size": size,
                            "mtime": mtime,
                            "parent": os.path.basename(root),
                            "item_type": "untransferred",
                        })
            except Exception as e:
                logger.error(f"扫描下载目录出错 ({dl_dir}): {e}")

        # 按修改时间排序，最旧的在前（更可能是垃圾）
        untransferred.sort(key=lambda x: x.get("mtime", 0))
        return untransferred

    def _scan_orphan_streams(self) -> List[Dict[str, Any]]:
        """扫描媒体库中源目录已删除、但整理目录仍残留的 strm 文件。"""
        if not self._orphan_scan_enabled:
            return []
        if not (self._orphan_scan_keep_disks or self._orphan_scan_source_dirs):
            return []

        orphans: List[Dict[str, Any]] = []
        keep_disks = self._orphan_scan_keep_disks
        use_parent_name_match = (not keep_disks) and bool(self._orphan_scan_source_dirs)
        parent_name_set = self._collect_source_dir_names(self._orphan_scan_source_dirs) if use_parent_name_match else set()

        for lib_dir in self._get_library_dirs():
            if not os.path.isdir(lib_dir):
                continue
            try:
                for root, dirs, files in os.walk(lib_dir):
                    if self._is_excluded(root) or self._is_reserved(root):
                        continue
                    dirs[:] = [d for d in dirs if not (self._is_excluded(os.path.join(root, d)) or self._is_reserved(os.path.join(root, d)))]
                    for name in files:
                        if not name.endswith(".strm"):
                            continue
                        if self._name_protected(name):
                            continue
                        filepath = os.path.join(root, name)
                        if os.path.islink(filepath):
                            continue
                        try:
                            with open(filepath, "r", encoding="utf-8", errors="replace") as f:
                                content = f.read().strip()
                        except OSError:
                            continue

                        disk = self._detect_disk_from_strm(content)
                        is_orphan = False
                        reason = ""

                        if keep_disks:
                            if not disk or not any(kw.lower() in disk.lower() for kw in keep_disks):
                                is_orphan = True
                                reason = f"网盘类型 '{disk or '未知'}' 不在保留白名单中"
                        elif use_parent_name_match and parent_name_set:
                            parent_basename = os.path.basename(root)
                            if parent_basename not in parent_name_set:
                                is_orphan = True
                                reason = f"父目录 '{parent_basename}' 在源目录中不存在"
                        else:
                            continue

                        if is_orphan:
                            orphans.append({
                                "path": filepath,
                                "parent": os.path.dirname(filepath),
                                "parent_name": os.path.basename(root),
                                "disk": disk or "未知",
                                "reason": reason,
                                "item_type": "orphan_stream",
                            })
            except Exception as e:
                logger.error(f"扫描孤儿 strm 出错 ({lib_dir}): {e}")

        # 为每个孤儿标记同父目录是否有有效 strm（供删除时判断是否可安全联动清理）
        orphan_parents = {}
        for o in orphans:
            pp = o["parent"]
            if pp not in orphan_parents:
                orphan_parents[pp] = self._has_valid_strm_in_dir(pp, exclude_orphans=[x["path"] for x in orphans])
        for o in orphans:
            o["has_valid_sibling"] = orphan_parents.get(o["parent"], False)

        return orphans

    def _has_valid_strm_in_dir(self, dir_path: str, exclude_orphans: Optional[List[str]] = None) -> bool:
        """检查目录下是否存在有效（非孤儿）的 strm 文件。

        有效判定：strm 文件不在 exclude_orphans 列表中，且内容指向的网盘在保留白名单内
        （或白名单为空时只要不在孤儿列表中即视为有效）。
        """
        if not dir_path or not os.path.isdir(dir_path):
            return False
        exclude_set = set(exclude_orphans or [])
        try:
            for name in os.listdir(dir_path):
                if not name.endswith(".strm"):
                    continue
                fp = os.path.join(dir_path, name)
                if fp in exclude_set:
                    continue
                if not os.path.isfile(fp):
                    continue
                # 能读取内容就认为有效
                try:
                    with open(fp, "r", encoding="utf-8", errors="replace") as f:
                        content = f.read().strip()
                    if content:
                        return True
                except OSError:
                    pass
        except OSError:
            pass
        return False

    def _is_untransfer_excluded(self, path: str) -> bool:
        """检查未整理资源是否被全局排除目录或全局保护名称命中。

        统一走全局配置：排除目录与保护名称在设置页只配一处，所有扫描共用。
        """
        if self._is_excluded(path):
            return True
        name = os.path.basename(path)
        parent = os.path.basename(os.path.dirname(path))
        return self._name_protected(name) or self._name_protected(parent)

    def _get_library_dirs(self) -> List[str]:
        """获取所有媒体库目录。

        来源：系统目录配置中的媒体库路径 → 常见媒体库根兜底。
        结果会剔除被上级目录覆盖的子目录，避免重复扫描。
        """
        raw: List[str] = []

        for d in self._load_dir_configs():
            lp = getattr(d, "library_path", None)
            if lp:
                raw.append(str(lp))

        for fallback in ("/media/movie", "/media/tv", "/media/music"):
            if os.path.isdir(fallback):
                raw.append(fallback)

        norm: List[str] = []
        for p in raw:
            s = str(p).strip()
            if not s:
                continue
            s = os.path.normpath(s)
            if s not in norm:
                norm.append(s)

        result: List[str] = []
        for p in sorted(norm, key=len):
            if any(p == q or p.startswith(q + os.sep) for q in result):
                continue
            result.append(p)
        return result

    def _is_excluded(self, path: str) -> bool:
        """检查路径是否在排除列表中。"""
        p = os.path.normpath(path)
        for exclude in self._exclude_dirs:
            e = os.path.normpath(exclude)
            if p == e or p.startswith(e + os.sep):
                return True
        return False

    def _name_protected(self, name: str) -> bool:
        """检查名称是否命中保护名单（喜欢的电影/剧集等）。

        命中保护名单的作品整项不扫描、不展示、不参与删除。
        不区分大小写，支持子串匹配（如「寻梦环游记」可保护该作品所有相关文件）。
        """
        if not self._protect_name_keywords:
            return False
        nl = (name or "").lower()
        if not nl:
            return False
        return any(k in nl for k in self._protect_name_keywords)

    # ==================== 安全兜底 ====================

    def _is_reserved(self, path: str) -> bool:
        """判断路径是否命中保留标记（内置 + 用户配置关键词）。

        逐段检查路径组件，任一段命中即视为「勿删」：扫描不出候选，删除直接拒绝。
        用于保种目录、契约目录、用户上传区等明确不应参与清理的位置。
        """
        p = os.path.normpath(path or "")
        if not p:
            return True
        markers = set(PATH_RESERVED_MARKERS) | {k for k in (self._reserved_keywords or []) if k}
        if not markers:
            return False
        parts = p.strip(os.sep).split(os.sep)
        for seg in parts:
            seg_l = seg.lower()
            if any(m in seg_l for m in markers):
                return True
        return False

    def _active_downloader_paths(self) -> set:
        """返回下载器中仍在做种/下载的文件路径集合。

        这些文件属于活跃种子，即使没有 TransferHistory 记录也不能视为垃圾，
        否则会把正在保种的资源误判为「未整理资源」并删除，进而导致关联的
        媒体库软链接（整理模式为软链接时）全部失效。
        查询失败时返回空集合并记录日志，不影响主流程。
        """
        active: set = set()
        try:
            from app.helper.downloader import DownloaderHelper
            for t in DownloaderHelper.list_files() or []:
                dp = getattr(t, "download_path", None)
                fp = getattr(t, "path", None)
                if not dp or not fp:
                    continue
                full = fp if os.path.isabs(fp) else os.path.join(str(dp).strip(), fp)
                active.add(os.path.normpath(full))
        except Exception as e:
            logger.debug(f"查询下载器在册文件失败: {e}")
        return active

    def _remove_to_trash(self, path: str) -> Tuple[bool, str]:
        """把文件移入回收站（可恢复）。失败时返回 (False, 原因)。

        回收站不可用（无 GUI 桌面环境等）时由调用方回退到直接删除。
        """
        try:
            import send2trash
            send2trash.send2trash(path)
            return True, ""
        except Exception as e:
            return False, str(e)

    # ==================== 清理操作 ====================

    def _remove_file(self, path: str) -> Tuple[str, str]:
        """按配置的删除方式移除文件，返回 (实际方式, 消息)。

        - 回收站模式：优先软删除，成功后可恢复；send2trash 不可用时回退直接删除。
        - 直接删除模式：os.remove。
        """
        if self._delete_mode == _DELETE_MODE_TRASH:
            ok, err = self._remove_to_trash(path)
            if ok:
                return _DELETE_MODE_TRASH, "已移入回收站"
            logger.warning(f"回收站删除失败，回退直接删除: {path} ({err})")
            os.remove(path)
            return _DELETE_MODE_DELETE, "已删除"
        os.remove(path)
        return _DELETE_MODE_DELETE, "已删除"

    def _cleanup_after_delete(self, path: str, item_type: str = "") -> dict:
        """删除文件后的联动清理：保护期检查 + 刮削残留 + 转移记录 + 下载历史 + 空目录。

        整合自「清理媒体文件」插件的核心联动逻辑：
        0. 保护期检查：最近 24 小时内有整理记录的路径跳过（防止重新整理时误删）
        1. 按整理记录回溯「这一条」下载源文件并删除（严格一对一，不扩散到同种子
           其它文件、不整目录删除），解决「媒体库软链/整理目录删了，下载目录源文件
           仍占空间」的问题
        2. 清理同目录下同名的刮削文件（nfo/jpg/字幕等）
        3. 删除 TransferHistory 中该媒体库文件的记录（按 dest 匹配）
        4. 发送 DownloadFileDeleted 事件（带 hash，让下载器联动删种）
        5. 清理空的父目录（向上最多 3 层）

        开关：linked_cleanup=False 时只删文件本体，不做任何联动清理；
        linked_source_cleanup=False 时保留下载源文件，只做 2/3/4/5。
        """
        result = {"scrap_cleaned": 0, "history_cleaned": 0, "dirs_cleaned": 0,
                  "protected": False, "scrap_paths": [], "dirs_removed": [],
                  "source_file_cleaned": 0, "source_files": [], "source_size": 0,
                  "source_skipped": 0}
        if not self._linked_cleanup:
            logger.info(f"[资源清理] 联动删除已关闭，仅删除文件本体: {path}")
            return result
        filepath = Path(path)

        # 0. 保护期检查：最近 24 小时内有整理记录的路径跳过
        #    注意 TransferHistory.src 是下载源路径，媒体库侧要按 dest / dest_fileitem.path 匹配，
        #    否则这条保护期检查永远不会命中。
        try:
            from app.db import ScopedSession
            from app.db.models.transferhistory import TransferHistory
            import time as _time
            cutoff = _time.time() - 24 * 3600
            norm_lib = os.path.normpath(path)
            db = ScopedSession()
            try:
                latest = None
                for rec in db.query(TransferHistory).filter(
                    TransferHistory.date.isnot(None)
                ).all():
                    if norm_lib not in self._history_dest_paths(rec):
                        continue
                    if latest is None or str(rec.date or "") > str(latest or ""):
                        latest = rec.date
                if latest:
                    from datetime import datetime, timedelta
                    try:
                        dt = datetime.fromisoformat(str(latest)) if isinstance(latest, str) else latest
                        if hasattr(dt, 'timestamp'):
                            if dt.timestamp() > cutoff:
                                result["protected"] = True
                                logger.info(f"[资源清理] 路径在保护期内（最近 24h 有整理记录），跳过联动清理: {path}")
                                return result
                    except Exception:
                        pass
            finally:
                db.close()
        except Exception as e:
            logger.warning(f"[资源清理] 保护期检查失败: {e}")

        # 1. 联动删除下载源文件（媒体库路径 → 整理记录 → 下载目录源文件）
        try:
            src_result = self._cleanup_download_sources(path)
            result["source_file_cleaned"] += src_result.get("deleted", 0)
            result["source_files"].extend(src_result.get("paths") or [])
            result["source_size"] += src_result.get("size", 0) or 0
            result["source_skipped"] += src_result.get("skipped", 0)
            result["dirs_cleaned"] += src_result.get("dirs_cleaned", 0) or 0
            result["dirs_removed"].extend(src_result.get("dirs_removed") or [])
        except Exception as e:
            logger.warning(f"[资源清理] 联动删除下载源文件失败: {e}")

        try:
            # 1. 清理刮削残留
            if filepath.parent and os.path.isdir(filepath.parent):
                name_prefix = filepath.stem
                for f in os.listdir(filepath.parent):
                    if f.startswith(name_prefix):
                        fp = filepath.parent / f
                        ext = fp.suffix.lower()
                        if ext in (".nfo", ".jpg", ".png", ".srt", ".ass", ".ssa", ".sub", ".idx"):
                            try:
                                os.remove(fp)
                                result["scrap_cleaned"] += 1
                                result["scrap_paths"].append(str(fp))
                            except OSError:
                                pass
        except Exception as e:
            logger.warning(f"[资源清理] 清理刮削残留失败: {e}")

        # 2. 删除转移记录
        #    注意：TransferHistory.src 存的是「下载源文件」路径，媒体库文件路径在 dest /
        #    dest_fileitem.path 里。早期实现用 src == 媒体库路径 查询，永远命中 0 条，
        #    导致整理记录实际从未被清理。这里改为按媒体库侧路径匹配。
        try:
            from app.db import ScopedSession
            from app.db.models.transferhistory import TransferHistory
            db = ScopedSession()
            try:
                norm_lib = os.path.normpath(path)
                records = [
                    r for r in db.query(TransferHistory).all()
                    if norm_lib in self._history_dest_paths(r)
                ]
                for rec in records:
                    db.delete(rec)
                    result["history_cleaned"] += 1
                if result["history_cleaned"]:
                    db.commit()
            finally:
                db.close()
        except Exception as e:
            logger.warning(f"[资源清理] 清理转移记录失败: {e}")

        # 3. 发送 DownloadFileDeleted 事件（联动删种，携带 hash 才能定位到种子任务）
        try:
            from app.core.event import eventmanager
            from app.schemas.types import EventType
            hashes = {r.get("hash") for r in records if isinstance(r, dict) and r.get("hash")}
            if not hashes:
                hashes = {""}
            for h in hashes:
                eventmanager.send_event(EventType.DownloadFileDeleted, {"src": path, "hash": h})
        except Exception as e:
            logger.warning(f"[资源清理] 发送删除事件失败: {e}")

        # 4. 清理空目录（向上最多 3 层）
        try:
            parent = filepath.parent
            for _ in range(3):
                if not parent or not os.path.isdir(parent):
                    break
                if parent in self._get_library_dirs():
                    break
                if not os.listdir(parent):
                    os.rmdir(parent)
                    result["dirs_cleaned"] += 1
                    result["dirs_removed"].append(str(parent))
                    parent = parent.parent
                else:
                    break
        except Exception as e:
            logger.warning(f"[资源清理] 清理空目录失败: {e}")

        return result

    def _cleanup_download_sources(self, path: str) -> dict:
        """按整理记录回溯「这一个」下载源文件并删除，严格一对一。

        背景：整理模式为「软链接/硬链接」时，媒体库里只是指向下载目录的链接，
        删掉链接只释放了链接本身（几乎为 0 字节），下载目录里的源文件仍然占满磁盘。
        因此顺着 TransferHistory 把这条记录对应的源文件一并清掉。

        一对一原则（用户明确要求）：
        - 删一个媒体库文件，就只删它那条整理记录对应的**一个**源文件；
        - 不按 download_hash 扩散到同种子的其它文件（整季/合集不会被连带删除）；
        - 源路径是目录时也不整目录递归删除（宁可不删，也不扩大范围）。

        回溯链路（只信整理记录，不做路径猜测）：
        1. 用媒体库路径匹配 ``dest`` / ``dest_fileitem.path``，取出对应记录的 ``src``。
        2. 只保留「确实位于下载目录内的普通文件」路径，媒体库路径一律不碰；
           源路径不存在、是目录、是链接时跳过。
        3. 安全复核后按配置方式删除：保留/排除路径跳过，保护期内（最近 24h
           有整理记录）跳过。
        4. 顺手清理源文件所在目录的空目录（不越过下载根），并发送带 hash 的
           DownloadFileDeleted 事件，让下载器把已经空掉的种子任务移除。

        返回：{"deleted", "paths", "size", "skipped", "dirs_cleaned", "dirs_removed"}。
        """
        out = {"deleted": 0, "paths": [], "size": 0, "skipped": 0,
               "dirs_cleaned": 0, "dirs_removed": []}
        if not (self._linked_cleanup and self._linked_source_cleanup):
            return out
        if not path:
            return out
        norm = os.path.normpath(path)

        records: List[Dict[str, Any]] = []
        try:
            from app.db import ScopedSession
            from app.db.models.transferhistory import TransferHistory
            db = ScopedSession()
            try:
                # dest 与 dest_fileitem.path 同时匹配：整理记录里两者都指向媒体库文件，
                # 用其中任意一个命中都说明「这条记录就是把该源文件整理成当前这个库文件」。
                # 同一库文件可能存在多条历史（重复整理、洗版、以及极少量的错误识别），
                # 一对一原则下只认最新一条，避免删一个库文件连带删掉多个源文件。
                for r in db.query(TransferHistory).filter(TransferHistory.src.isnot(None)).all():
                    if norm in self._history_dest_paths(r):
                        records.append({"src": os.path.normpath(r.src or ""),
                                        "hash": r.download_hash,
                                        "date": str(r.date or "")})
            finally:
                db.close()
        except Exception as e:
            logger.warning(f"[资源清理] 回溯整理记录失败，跳过下载源清理: {e}")
            return out

        if not records:
            return out

        # 只保留最新一条整理记录对应的源文件：严格一对一
        newest = max(records, key=lambda x: x.get("date") or "")
        records = [newest]

        # 下载目录根集合：只有落在下载根里的路径才算「下载源」，避免误删媒体库实体
        download_roots = self._download_roots()

        def _in_download_roots(p: str) -> bool:
            """判断路径是否位于任一配置的下载目录内。"""
            for root in download_roots:
                if p == root or p.startswith(root + os.sep):
                    return True
            return False

        deleted_paths: List[str] = []
        hashes_to_delete: set = set()
        # 去重后逐个处理：同一条库文件理论上只对应一个源文件，重复记录也只删一次
        for rec in {r["src"]: r for r in records if r.get("src")}.values():
            src_path = rec["src"]
            if not _in_download_roots(src_path):
                out["skipped"] += 1
                logger.info(f"[资源清理] 源文件不在下载目录内，跳过: {src_path}")
                continue
            if self._is_reserved(src_path) or self._is_excluded(src_path):
                out["skipped"] += 1
                logger.info(f"[资源清理] 下载源位于保留/排除路径，跳过: {src_path}")
                continue
            # 只处理真实存在的普通文件：目录/链接/已删除的一律不动，
            # 避免「删一集变成删一季」。链接本身几乎不占空间，没必要也无法在这里释放。
            if not os.path.isfile(src_path) or os.path.islink(src_path):
                if os.path.isdir(src_path):
                    out["skipped"] += 1
                    logger.info(f"[资源清理] 整理记录指向目录，按一对一原则跳过: {src_path}")
                continue
            try:
                out["size"] += os.path.getsize(src_path)
            except OSError:
                pass
            try:
                self._remove_file(src_path)
                out["deleted"] += 1
                out["paths"].append(src_path)
                deleted_paths.append(src_path)
            except Exception as e:
                logger.warning(f"[资源清理] 删除下载源失败: {src_path} ({e})")
                continue
            if rec.get("hash"):
                hashes_to_delete.add(str(rec["hash"]))

        # 联动删种：带 hash 才能让 DownloadChain 定位到种子任务；缺失时由
        # 下载器自身按文件缺失处理，不额外推断。
        try:
            from app.core.event import eventmanager
            from app.schemas.types import EventType
            for h in hashes_to_delete:
                eventmanager.send_event(EventType.DownloadFileDeleted, {"src": path, "hash": h})
        except Exception as e:
            logger.warning(f"[资源清理] 发送下载源删除事件失败: {e}")

        # 清理下载目录里因本次删除而变空的目录（向上最多 3 层，不越过下载根）
        try:
            for src_path in deleted_paths:
                parent = Path(src_path).parent
                for _ in range(3):
                    if not parent or not os.path.isdir(parent):
                        break
                    if str(parent) in download_roots or not _in_download_roots(str(parent)):
                        break
                    if os.listdir(parent):
                        break
                    os.rmdir(parent)
                    out["dirs_cleaned"] += 1
                    out["dirs_removed"].append(str(parent))
                    parent = parent.parent
        except Exception as e:
            logger.warning(f"[资源清理] 清理下载目录空目录失败: {e}")

        if out["deleted"]:
            logger.info(f"[资源清理] 一对一联动删除下载源文件 {out['deleted']} 个，"
                        f"释放 {self._format_size(out['size'])}")
        return out

    @staticmethod
    def _history_dest_paths(record) -> set:
        """从一条整理记录中提取媒体库侧路径集合（dest 与 dest_fileitem.path）。"""
        paths: set = set()
        try:
            dest = getattr(record, "dest", None)
            if dest:
                paths.add(os.path.normpath(str(dest)))
            dfi = getattr(record, "dest_fileitem", None)
            if isinstance(dfi, dict):
                p = dfi.get("path")
                if p:
                    paths.add(os.path.normpath(str(p)))
            elif isinstance(dfi, str) and dfi.strip():
                import json
                try:
                    parsed = json.loads(dfi)
                    p = (parsed or {}).get("path")
                    if p:
                        paths.add(os.path.normpath(str(p)))
                except Exception:
                    pass
        except Exception:
            pass
        return paths

    def _download_roots(self) -> List[str]:
        """返回所有配置的下载目录根路径（规范化、去重）。"""
        roots: List[str] = []
        try:
            for d in self._load_dir_configs():
                dp = getattr(d, "download_path", None)
                if dp:
                    roots.append(os.path.normpath(str(dp)))
        except Exception:
            pass
        for extra in ("/media/downloads", "/media/downloads/BT下载", "/media/downloads/网盘"):
            if os.path.isdir(extra):
                roots.append(os.path.normpath(extra))
        roots.extend(os.path.normpath(d) for d in (self._orphan_scan_source_dirs or []) if d)
        # 去重并保持最长（最精确）优先，避免父目录遮蔽子目录判断
        uniq: List[str] = []
        for r in sorted(set(roots), key=len, reverse=True):
            if r:
                uniq.append(r)
        return uniq

    def _is_path_in_transfer_history(self, path: str) -> Optional[str]:
        """反查某个文件路径是否出现在 TransferHistory 表里（任何状态）。

        这是"未整理"删除的最后一道防线：即使 _scan_untransferred 逻辑再次出 bug
        （例如 status 字段类型不匹配、路径规范化不一致），只要该文件在历史上曾
        经被整理过（无论成功或失败），删除时都会被拦截。

        返回命中记录的 status（字符串），未命中返回 None。
        """
        if not path:
            return None
        try:
            from app.db import ScopedSession
            from app.db.models.transferhistory import TransferHistory
            db = ScopedSession()
            try:
                norm = os.path.normpath(path)
                # 用 LIKE 前缀匹配以兼容路径规范化差异（尾部斜杠、大小写等）
                like = norm + "%"
                row = db.query(TransferHistory.src, TransferHistory.status).filter(
                    TransferHistory.src.like(like)
                ).first()
                if not row:
                    # 兜底：完全匹配（防御 SQL LIKE 通配符干扰）
                    row = db.query(TransferHistory.src, TransferHistory.status).filter(
                        TransferHistory.src == norm
                    ).first()
                if row:
                    return str(row[1]) if row[1] is not None else ""
                return None
            finally:
                db.close()
        except Exception as e:
            # 查库失败时保守拒绝删除，宁可漏删也不能误删
            logger.error(f"反查 TransferHistory 失败，保守拒绝删除: {path}, err={e}")
            return "query_error"

    def _delete_item(self, data: Optional[dict] = None, silent: bool = False) -> dict:
        """删除单个垃圾项。

        同时支持 POST body 与 GET 查询参数两种传入方式：页面里的行内删除按钮
        走 GET + 查询参数（前端事件不携带 body），直接调用时仍可用 POST body。
        """
        if data is None:
            data = {}
        item_type = data.get("type") or data.get("item_type")
        path = data.get("path", "") or ""
        item_id = data.get("id")
        try:
            item_id = int(item_id) if item_id not in (None, "") else None
        except (TypeError, ValueError):
            item_id = None

        # 统一守卫：保留路径不参与任何清理（保种/契约/勿删等标记目录）
        if item_type != "failed_transfer" and path and self._is_reserved(path):
            logger.warning(f"拒绝删除保留路径下的项目: {path}")
            msg = f"保留路径，已拒绝删除: {os.path.basename(path)}"
            if not silent:
                self._notify_result("删除被拒绝", msg, fail=True)
            return {"success": False, "message": msg}

        # 单条删除不再需要确认令牌：界面上的删除按钮本身就是用户的明确操作。
        # 旧逻辑要求令牌，但令牌只由批量确认流程设置，且页面每次渲染都会重置，
        # 导致单条删除永远被拒绝、点击后仅页面重渲染，看起来像“没反应”。
        # 批量删除仍由 _delete_all / _batch_delete_selected 自行把关。

        try:
            if item_type == "broken_symlink" and os.path.islink(path):
                # 删除断链本体 + 联动清理刮削残留/转移记录/空目录
                cleanup_result = self._cleanup_after_delete(path, item_type)
                os.remove(path)
                self._scan_results["broken_symlinks"] = [x for x in self._scan_results.get("broken_symlinks", []) if x.get("path") != path]
                self._update_summary()
                self.save_data("scan_results", self._scan_results)
                msg = f"已删除断链: {os.path.basename(path)}"
                if not silent:
                    self._notify_result("删除完成", msg, linked_cleanup=cleanup_result)
                return {"success": True, "message": msg, "type": "broken_symlink", "name": os.path.basename(path), "linked": cleanup_result}

            elif item_type == "empty_dir" and os.path.isdir(path) and not os.listdir(path):
                os.rmdir(path)
                self._scan_results["empty_dirs"] = [x for x in self._scan_results.get("empty_dirs", []) if x.get("path") != path]
                self._update_summary()
                self.save_data("scan_results", self._scan_results)
                msg = f"已删除空目录: {os.path.basename(path)}"
                if not silent:
                    self._notify_result("删除完成", msg)
                return {"success": True, "message": msg, "type": "empty_dir", "name": os.path.basename(path)}

            elif item_type == "hardlink" and os.path.isfile(path) and not os.path.islink(path):
                # 硬链删除 + 联动清理
                file_size = os.path.getsize(path) if os.path.isfile(path) else 0
                cleanup_result = self._cleanup_after_delete(path, item_type)
                mode_used, removed_msg = self._remove_file(path)
                self._scan_results["hardlinks"] = [x for x in self._scan_results.get("hardlinks", []) if x.get("path") != path]
                self._update_summary()
                self.save_data("scan_results", self._scan_results)
                msg = f"{removed_msg}硬链接: {os.path.basename(path)}"
                if not silent:
                    self._notify_result("删除完成", msg, linked_cleanup=cleanup_result, size=file_size)
                return {"success": True, "message": msg, "type": "hardlink", "name": os.path.basename(path), "linked": cleanup_result}

            elif item_type == "duplicate" and os.path.isfile(path) and not os.path.islink(path):
                # 重复文件删除 + 联动清理
                try:
                    dup_size = os.path.getsize(path)
                except OSError:
                    dup_size = 0
                cleanup_result = self._cleanup_after_delete(path, item_type)
                mode_used, removed_msg = self._remove_file(path)
                self._scan_results["duplicates"] = [x for x in self._scan_results.get("duplicates", []) if x.get("path") != path]
                self._update_summary()
                self.save_data("scan_results", self._scan_results)
                msg = f"{removed_msg}重复文件: {os.path.basename(path)}"
                if not silent:
                    self._notify_result("删除完成", msg, linked_cleanup=cleanup_result, size=dup_size)
                return {"success": True, "message": msg, "type": "duplicate", "name": os.path.basename(path), "linked": cleanup_result}

            elif item_type == "orphan_stream" and os.path.isfile(path) and not os.path.islink(path):
                # 只删除孤儿 strm 本体：同目录刮削残留、空目录与数据库记录由「清理媒体文件」插件负责
                cleanup_result = self._cleanup_after_delete(path, item_type)
                os.remove(path)
                self._scan_results["orphan_streams"] = [x for x in self._scan_results.get("orphan_streams", []) if x.get("path") != path]
                self._update_summary()
                self.save_data("scan_results", self._scan_results)
                msg = f"已删除孤儿 strm: {os.path.basename(path)}"
                if not silent:
                    self._notify_result("删除完成", msg, linked_cleanup=cleanup_result)
                return {"success": True, "message": msg, "type": "orphan_stream", "name": os.path.basename(path), "linked": cleanup_result}

            elif item_type == "failed_transfer" and item_id:
                from app.db import ScopedSession
                from app.db.models.transferhistory import TransferHistory
                db = ScopedSession()
                try:
                    record = db.query(TransferHistory).filter(TransferHistory.id == item_id).first()
                    if record:
                        db.delete(record)
                        db.commit()
                        self._scan_results["failed_transfers"] = [x for x in self._scan_results.get("failed_transfers", []) if x.get("id") != item_id]
                        self._update_summary()
                        self.save_data("scan_results", self._scan_results)
                        msg = f"已删除记录: {item_id}"
                        if not silent:
                            self._notify_result("删除完成", msg)
                        return {"success": True, "message": msg, "type": "failed_transfer", "name": f"记录 {item_id}"}
                finally:
                    db.close()

            elif item_type == "untransferred" and os.path.isfile(path) and not os.path.islink(path):
                # 保留路径强制拒绝：保种/契约等目录不参与清理
                if self._is_reserved(path):
                    logger.warning(f"拒绝删除保留路径下的文件: {path}")
                    msg = f"保留路径，已拒绝删除: {os.path.basename(path)}"
                    self._notify_result("删除被拒绝", msg, fail=True)
                    return {"success": False, "message": msg}
                # 下载器在册豁免：仍在做种/下载的文件即使无整理记录也不可视为垃圾
                if os.path.normpath(path) in self._active_downloader_paths():
                    logger.warning(f"拒绝删除下载器在册文件: {path}")
                    msg = f"仍在做种/下载，已拒绝删除: {os.path.basename(path)}"
                    self._notify_result("删除被拒绝", msg, fail=True)
                    return {"success": False, "message": msg}
                # 转移历史反查（最后一道防线）：只要文件曾在 TransferHistory 里出现过，
                # 无论成功或失败，都拒绝删除。即使 _scan_untransferred 再出 bug，这里也能兜底。
                hist_status = self._is_path_in_transfer_history(path)
                if hist_status is not None:
                    logger.warning(
                        f"拒绝删除：文件曾在 TransferHistory 中出现（status={hist_status}）: {path}"
                    )
                    msg = (
                        f"文件曾出现在整理记录中（status={hist_status}），"
                        f"已拒绝删除: {os.path.basename(path)}"
                    )
                    if not silent:
                        self._notify_result("删除被拒绝", msg, fail=True)
                    return {"success": False, "message": msg}
                # 联动清理 + 删除文件本体
                try:
                    size = os.path.getsize(path)
                except OSError:
                    size = 0
                cleanup_result = self._cleanup_after_delete(path, item_type)
                mode_used, removed_msg = self._remove_file(path)
                self._scan_results["untransferred"] = [x for x in self._scan_results.get("untransferred", []) if x.get("path") != path]
                self._update_summary()
                self.save_data("scan_results", self._scan_results)
                size_str = self._format_size(size) if size else ""
                msg = f"{removed_msg}未整理文件: {os.path.basename(path)}" + (f"（{size_str}）" if size_str else "")
                if not silent:
                    self._notify_result("删除完成", msg, linked_cleanup=cleanup_result, size=size)
                return {"success": True, "message": msg, "type": "untransferred", "name": os.path.basename(path), "linked": cleanup_result}

            elif item_type == "zero_byte" and os.path.isfile(path) and not os.path.islink(path):
                # 零字节文件：不含任何内容，无条件可删。删除前复核大小，
                # 防止扫描之后文件被写入内容（例如下载续传补全）而被误删。
                try:
                    if os.path.getsize(path) != 0:
                        msg = f"文件已不再为空，已拒绝删除: {os.path.basename(path)}"
                        logger.warning(msg)
                        self._notify_result("删除被拒绝", msg, fail=True)
                        return {"success": False, "message": msg}
                except OSError:
                    msg = f"文件不存在，已跳过: {os.path.basename(path)}"
                    return {"success": False, "message": msg}
                os.remove(path)
                self._scan_results["zero_byte"] = [x for x in self._scan_results.get("zero_byte", []) if x.get("path") != path]
                self._update_summary()
                self.save_data("scan_results", self._scan_results)
                msg = f"已删除零字节文件: {os.path.basename(path)}"
                if not silent:
                    self._notify_result("删除完成", msg)
                return {"success": True, "message": msg, "type": "zero_byte", "name": os.path.basename(path)}

            elif item_type == "download_duplicate_of_entity" and os.path.isfile(path) and not os.path.islink(path):
                # 下载库中媒体库已有实体副本的源文件：删除不会丢失内容，
                # 但这是本次最容易被误判的一类，删除前必须实时复核前提——
                # 媒体库里那份必须是真实体且仍然存在。扫描时成立、删除时前提
                # 已变化（例如那份实体被别的操作删了），此时删下载源就会造成
                # 真丢失，所以前提不再成立就直接拒绝。
                if not self._has_library_entity_copy(path):
                    msg = f"媒体库实体副本已不存在，前提不成立，已拒绝删除: {os.path.basename(path)}"
                    logger.warning(msg)
                    self._notify_result("删除被拒绝", msg, fail=True)
                    return {"success": False, "message": msg}
                # 保种/契约等保留路径不删
                if self._is_reserved(path):
                    msg = f"保留路径，已拒绝删除: {os.path.basename(path)}"
                    self._notify_result("删除被拒绝", msg, fail=True)
                    return {"success": False, "message": msg}
                mode_used, removed_msg = self._remove_file(path)
                self._scan_results["download_duplicate_of_entity"] = [
                    x for x in self._scan_results.get("download_duplicate_of_entity", []) if x.get("path") != path
                ]
                self._update_summary()
                self.save_data("scan_results", self._scan_results)
                dup_size = self._sum_items_size([{"path": path}])
                msg = f"{removed_msg}冗余下载源: {os.path.basename(path)}"
                if not silent:
                    self._notify_result("删除完成", msg, size=dup_size)
                return {"success": True, "message": msg, "type": "download_duplicate_of_entity", "name": os.path.basename(path)}

            elif item_type == "library_entity" and os.path.isfile(path) and not os.path.islink(path):
                # 媒体库实体文件：删除后需要用户重新整理为软链才能恢复播放，
                # 这一步不是自动的，所以在界面文案里已经写明"删除后需重新整理"。
                if self._is_reserved(path):
                    msg = f"保留路径，已拒绝删除: {os.path.basename(path)}"
                    self._notify_result("删除被拒绝", msg, fail=True)
                    return {"success": False, "message": msg}
                mode_used, removed_msg = self._remove_file(path)
                self._scan_results["library_entity"] = [x for x in self._scan_results.get("library_entity", []) if x.get("path") != path]
                self._update_summary()
                self.save_data("scan_results", self._scan_results)
                ent_size = self._sum_items_size([{"path": path}])
                msg = f"{removed_msg}媒体库实体文件: {os.path.basename(path)}"
                if not silent:
                    self._notify_result("删除完成", msg, size=ent_size)
                return {"success": True, "message": msg, "type": "library_entity", "name": os.path.basename(path)}

            elif item_type == "orphan_media_dir":
                # 孤儿媒体目录：只有刮削元数据、无视频。这里必须实时复核"无有效视频"，
                # 因为该判定是整个删除操作安全性的唯一依据——如果用户在扫描后又把
                # 视频拷回这个目录，无条件 rmtree 就会删掉真内容。复核不通过即拒绝。
                if not os.path.isdir(path):
                    return {"success": False, "message": f"目录不存在，已跳过: {os.path.basename(path)}"}
                if self._is_reserved(path):
                    msg = f"保留路径，已拒绝删除: {os.path.basename(path)}"
                    self._notify_result("删除被拒绝", msg, fail=True)
                    return {"success": False, "message": msg}
                video_exts = self._video_exts or {".mkv", ".mp4", ".avi", ".ts", ".iso", ".m4v", ".mpg"}
                for dirpath, _dirnames, filenames in os.walk(path):
                    for f in filenames:
                        fp = os.path.join(dirpath, f)
                        if os.path.islink(fp):
                            if os.path.exists(fp) and os.path.splitext(f)[1].lower() in video_exts:
                                msg = f"目录内已存在有效视频链接，前提不成立，已拒绝删除: {os.path.basename(path)}"
                                logger.warning(msg)
                                self._notify_result("删除被拒绝", msg, fail=True)
                                return {"success": False, "message": msg}
                        elif os.path.splitext(f)[1].lower() in video_exts and os.path.isfile(fp):
                            msg = f"目录内已存在视频文件，前提不成立，已拒绝删除: {os.path.basename(path)}"
                            logger.warning(msg)
                            self._notify_result("删除被拒绝", msg, fail=True)
                            return {"success": False, "message": msg}
                try:
                    shutil.rmtree(path)
                except OSError as e:
                    msg = f"删除孤儿目录失败: {os.path.basename(path)}（{e}）"
                    logger.error(msg)
                    self._notify_result("删除失败", msg, fail=True)
                    return {"success": False, "message": msg}
                self._scan_results["orphan_media_dir"] = [x for x in self._scan_results.get("orphan_media_dir", []) if x.get("path") != path]
                self._update_summary()
                self.save_data("scan_results", self._scan_results)
                omd_size = self._sum_items_size([{"type": "orphan_media_dir", "path": path}])
                msg = f"已删除孤儿媒体目录: {os.path.basename(path)}"
                if not silent:
                    self._notify_result("删除完成", msg, size=omd_size)
                return {"success": True, "message": msg, "type": "orphan_media_dir", "name": os.path.basename(path)}

            elif item_type == "emby_watched":
                # Emby 已看/久不看资源：删除媒体库文件 + 联动清理 + 可选删除 Emby 媒体库条目。
                # item 由 _resolve_selected_items / _collect_all_items 传入，含 path / item_id / title / image。
                emby_item_id = data.get("item_id") or ""
                emby_title = data.get("title") or ""
                emby_path = path or ""
                # 1) 先删媒体库文件（如果 path 存在且是文件/软链）
                file_deleted = False
                file_size = 0
                cleanup_result = {"scrap_cleaned": 0, "history_cleaned": 0, "dirs_cleaned": 0,
                                  "protected": False, "scrap_paths": [], "dirs_removed": []}
                if emby_path and (os.path.isfile(emby_path) or os.path.islink(emby_path)):
                    if self._is_reserved(emby_path):
                        msg = f"保留路径，已拒绝删除: {os.path.basename(emby_path)}"
                        logger.warning(msg)
                        if not silent:
                            self._notify_result("删除被拒绝", msg, fail=True)
                        return {"success": False, "message": msg}
                    try:
                        file_size = os.path.getsize(emby_path) if os.path.isfile(emby_path) else 0
                    except OSError:
                        file_size = 0
                    cleanup_result = self._cleanup_after_delete(emby_path, item_type)
                    mode_used, removed_msg = self._remove_file(emby_path)
                    file_deleted = True
                    file_msg = f"{removed_msg}媒体文件: {os.path.basename(emby_path)}"
                else:
                    file_msg = "媒体文件路径不存在，已跳过文件删除"
                # 2) 可选删除 Emby 媒体库条目（让媒体服务器不再显示该条目）
                emby_deleted = False
                if emby_item_id and self._emby_delete_item:
                    emby_deleted = self._emby_delete_media_item(emby_item_id)
                # 3) 更新扫描结果
                self._scan_results["emby_watched"] = [
                    x for x in self._scan_results.get("emby_watched", []) if x.get("item_id") != emby_item_id
                ]
                self._update_summary()
                self.save_data("scan_results", self._scan_results)
                parts = [file_msg]
                if emby_item_id:
                    if self._emby_delete_item:
                        parts.append("Emby条目" + ("已删除" if emby_deleted else "删除失败"))
                    else:
                        parts.append("Emby条目保留（联动关闭）")
                msg = f"已删除: {emby_title or os.path.basename(emby_path) or emby_item_id}｜" + "；".join(parts)
                if not silent:
                    self._notify_result("删除完成", msg, linked_cleanup=cleanup_result, size=file_size)
                return {"success": True, "message": msg, "type": "emby_watched",
                        "name": emby_title or os.path.basename(emby_path) or emby_item_id,
                        "linked": cleanup_result}

            msg = "无法删除（项目可能已不存在或参数不匹配）"
            if not silent:
                self._notify_result("删除失败", msg, fail=True)
            return {"success": False, "message": msg}

        except Exception as e:
            logger.error(f"删除失败: {e}")
            msg = f"删除异常: {e}"
            if not silent:
                self._notify_result("删除失败", msg, fail=True)
            return {"success": False, "message": msg}

    def _delete_all(self, data: dict = None, silent: bool = False) -> dict:
        """删除所有扫描到的垃圾项。"""
        if not silent and not self._delete_item_confirmed:
            logger.warning("拒绝未经确认的全部删除")
            return {"success": False, "message": "未经确认流程，已拒绝全部删除"}
        results = self._scan_results
        if not results:
            return {"success": False, "message": "请先扫描"}

        items = []
        for item in results.get("broken_symlinks", []):
            items.append({"type": "broken_symlink", "path": item["path"]})
        for item in results.get("hardlinks", []):
            items.append({"type": "hardlink", "path": item["path"]})
        for item in results.get("duplicates", []):
            items.append({"type": "duplicate", "path": item["path"]})
        for item in results.get("empty_dirs", []):
            items.append({"type": "empty_dir", "path": item["path"]})
        for item in results.get("failed_transfers", []):
            items.append({"type": "failed_transfer", "id": item["id"]})
        for item in results.get("orphan_streams", []):
            items.append({"type": "orphan_stream", "path": item["path"]})
        for item in results.get("untransferred", []):
            items.append({"type": "untransferred", "path": item["path"]})
        for item in results.get("library_entity", []):
            items.append({"type": "library_entity", "path": item["path"]})
        for item in results.get("download_duplicate_of_entity", []):
            items.append({"type": "download_duplicate_of_entity", "path": item["path"]})
        for item in results.get("zero_byte", []):
            items.append({"type": "zero_byte", "path": item["path"]})
        for item in results.get("orphan_media_dir", []):
            items.append({"type": "orphan_media_dir", "path": item["path"]})

        if not items:
            return {"success": True, "message": "没有需要删除的项目"}

        success_count = 0
        fail_count = 0
        type_counter: Dict[str, int] = {}
        type_size: Dict[str, int] = {}
        agg_scrap = agg_history = agg_dirs = 0
        agg_protected = False
        agg_rejected = 0
        all_scrap_paths: List[str] = []
        all_dirs_removed: List[str] = []
        failed_names: List[str] = []
        deleted_names: List[str] = []
        for item in items:
            itype = item.get("type", "")
            type_size[itype] = type_size.get(itype, 0) + self._item_size_of(item)
            result = self._delete_item(item, silent=True)
            if result.get("success"):
                success_count += 1
                rtype = result.get("type") or itype
                type_counter[rtype] = type_counter.get(rtype, 0) + 1
                deleted_names.append(result.get("name") or os.path.basename(item.get("path") or ""))
                lc = result.get("linked") or {}
                agg_scrap += lc.get("scrap_cleaned", 0) or 0
                agg_history += lc.get("history_cleaned", 0) or 0
                agg_dirs += lc.get("dirs_cleaned", 0) or 0
                all_scrap_paths.extend(lc.get("scrap_paths") or [])
                all_dirs_removed.extend(lc.get("dirs_removed") or [])
                if lc.get("protected"):
                    agg_protected = True
            else:
                fail_count += 1
                failed_names.append(result.get("name") or os.path.basename(item.get("path") or ""))
                if "拒绝" in str(result.get("message", "")):
                    agg_rejected += 1

        if agg_rejected:
            detail_lines.append(f"其中 {agg_rejected} 项因保护规则被拒绝删除")
            if failed_names:
                detail_lines.append("拒绝项: " + "、".join(self._short_name(n) for n in failed_names[:8]))
        total_size = sum(type_size.get(k, 0) for k in type_counter)
        linked = None
        if agg_protected:
            linked = {"scrap_cleaned": 0, "history_cleaned": 0, "dirs_cleaned": 0, "protected": True}
        elif agg_scrap or agg_history or agg_dirs:
            linked = {"scrap_cleaned": agg_scrap, "history_cleaned": agg_history, "dirs_cleaned": agg_dirs,
                      "protected": False, "scrap_paths": all_scrap_paths, "dirs_removed": all_dirs_removed}
        msg = f"成功删除 {success_count} 项" + (f"，失败 {fail_count} 项" if fail_count else "")
        self._notify_result(
            "全部删除完成", msg, fail=bool(fail_count),
            linked_cleanup=linked, size=total_size,
            top_items=[self._short_name(n) for n in deleted_names],
        )
        return {"success": fail_count == 0, "message": msg}

    def _has_library_entity_copy(self, download_path: str) -> bool:
        """实时判断媒体库中是否存在 download_path 的独立实体副本。

        用于「下载库冗余」删除前的前提复核：只有媒体库里那份是实体文件
        （不是软链、且未被删除）时，删下载源才真正安全。跨设备与同设备的
        硬链接、实体拷贝两种情况都要覆盖，因此同时按 realpath 和
        (st_dev, st_ino) 双键比对。
        """
        target_real = os.path.normpath(os.path.realpath(download_path))
        target_ino: Optional[Tuple[int, int]] = None
        try:
            st = os.stat(download_path)
            target_ino = (st.st_dev, st.st_ino)
        except OSError:
            target_ino = None

        _, lib_entities, _ = self._collect_media_files()
        for p in lib_entities:
            try:
                if os.path.normpath(os.path.realpath(p)) == target_real:
                    return True
                st = os.stat(p)
                if target_ino and (st.st_dev, st.st_ino) == target_ino:
                    return True
            except OSError:
                continue
        return False

    def _update_summary(self):
        """更新统计信息。"""
        results = self._scan_results
        results["summary"] = {
            "broken_symlinks": len(results.get("broken_symlinks", [])),
            "hardlinks": len(results.get("hardlinks", [])),
            "duplicates": len(results.get("duplicates", [])),
            "empty_dirs": len(results.get("empty_dirs", [])),
            "failed_transfers": len(results.get("failed_transfers", [])),
            "orphan_streams": len(results.get("orphan_streams", [])),
            "untransferred": len(results.get("untransferred", [])),
            "library_entity": len(results.get("library_entity", [])),
            "download_duplicate_of_entity": len(results.get("download_duplicate_of_entity", [])),
            "zero_byte": len(results.get("zero_byte", [])),
            "orphan_media_dir": len(results.get("orphan_media_dir", [])),
            "emby_watched": len(results.get("emby_watched", [])),
            "total": len(results.get("broken_symlinks", [])) + len(results.get("hardlinks", []))
            + len(results.get("duplicates", [])) + len(results.get("empty_dirs", []))
            + len(results.get("failed_transfers", [])) + len(results.get("orphan_streams", []))
            + len(results.get("untransferred", [])) + len(results.get("library_entity", []))
            + len(results.get("download_duplicate_of_entity", [])) + len(results.get("zero_byte", []))
            + len(results.get("orphan_media_dir", [])) + len(results.get("emby_watched", [])),
        }

    # ==================== 交互端点（选中 / 批量 / 刷新） ====================

    def _toggle_select(self, data: dict) -> dict:
        """切换单个项目的选中状态。key 形如 b:0 / e:3 / f:12。"""
        key = data.get("key", "")
        if not key:
            return {"success": False, "message": "缺少 key"}
        if key in self._selected:
            self._selected.pop(key, None)
        else:
            # 记录选中项的类型，便于批量删除时定位
            kind = key.split(":", 1)[0]
            self._selected[key] = kind
        return {"success": True, "selected": len(self._selected)}

    def _select_clear(self) -> dict:
        """清空所有选中。"""
        self._selected = {}
        return {"success": True, "selected": 0}

    _CATEGORY_PREFIXES = ("b", "h", "d", "e", "f", "s", "u", "l", "r", "z", "o", "w")

    def _cat_visible(self, prefix: str) -> bool:
        """判断某个分类区块在当前分类视图下是否应显示。

        未设置筛选时全部显示；设置后只显示对应分类。
        分类视图只影响"显示哪些区块"，不改变各分类内部顺序与下标，
        因此选中 key 与删除定位不受影响，不会出现选错/删错。
        """
        return not self._category_filter or self._category_filter == prefix

    def _filter_category(self, category: str = "") -> dict:
        """切换分类视图：传入分类前缀只看该类，传入空或再次点击同类则恢复全部。

        切换时清空已选中项目，避免"只在 A 类勾选、切到 B 类后误删 A 类"的问题。
        """
        cat = str(category or "").strip().lower()
        if cat and cat not in self._CATEGORY_PREFIXES:
            return {"success": False, "message": "无效的分类"}
        # 再次点击同一分类 = 取消筛选
        if cat and cat == self._category_filter:
            self._category_filter = ""
        else:
            self._category_filter = cat
        # 切换视图清空选中：筛选后不可见的已选项若残留，会导致删除范围超出预期
        self._selected = {}
        return {"success": True, "category_filter": self._category_filter}

    def _visible_keys(self, category: Optional[str] = None) -> List[str]:
        """返回当前可见（页面展示的）项目的 key，顺序与 get_page 渲染完全一致。

        key 采用「分类前缀:原始下标」，原始下标始终指向未筛选结果的前 100 条，
        因此筛选只影响"显示哪些"，不会改变 key 与项目的对应关系，杜绝删错项。
        Emby 分类额外叠加已看/久不看/电影/剧集/路径筛选，保证「全选」只选可见项。
        """
        mapping = (("broken_symlinks", "b"), ("hardlinks", "h"), ("duplicates", "d"), ("empty_dirs", "e"), ("orphan_streams", "s"), ("failed_transfers", "f"), ("untransferred", "u"),
                   ("library_entity", "l"), ("download_duplicate_of_entity", "r"), ("zero_byte", "z"), ("orphan_media_dir", "o"), ("emby_watched", "w"))
        if category:
            mapping = [m for m in mapping if m[1] == category]
        keys: List[str] = []
        for cat, prefix in mapping:
            items = (self._scan_results or {}).get(cat, [])
            for i in range(min(100, len(items))):
                if prefix == "w" and not self._emby_match(items[i]):
                    continue
                keys.append(f"{prefix}:{i}")
        return keys

    # ==================== Emby 细分筛选 ====================

    @staticmethod
    def _emby_status_of(item: Dict[str, Any]) -> str:
        """取 Emby 条目的观看状态：watched(已看) / unwatched(久不看)。"""
        return "watched" if str(item.get("reason") or "") == "已看" else "unwatched"

    @staticmethod
    def _emby_path_prefix(path: str) -> str:
        """从资源路径提取关键路径前缀（最多三级目录），用于路径筛选按钮。

        例如 /media/tv/国产剧/红楼梦 (1987)/S01E01.mkv → /media/tv/国产剧
        只取前三级，避免把完整长路径塞进筛选按钮。
        """
        if not path:
            return ""
        parts = [p for p in str(path).strip("/").split("/") if p]
        if not parts:
            return ""
        dirs = parts[:-1] if len(parts) > 1 else parts
        return "/" + "/".join(dirs[:3])

    def _emby_match(self, item: Dict[str, Any]) -> bool:
        """判断某条 Emby 资源是否满足当前 Emby 筛选与关键词条件（空条件视为全部）。"""
        f = self._emby_filter or {}
        status = str(f.get("emby_status") or "")
        itype = str(f.get("emby_type") or "")
        path = str(f.get("emby_path") or "")
        if status and self._emby_status_of(item) != status:
            return False
        if itype and str(item.get("type") or "") != itype:
            return False
        if path:
            p = str(item.get("path") or "")
            if not (p == path or p.startswith(path.rstrip("/") + "/")):
                return False
        # 关键词搜索：标题 / 路径任一包含即命中，支持空格分隔的多关键词（全部命中才算）
        kw = str(self._emby_search or "").strip().lower()
        if kw:
            hay = (str(item.get("title") or "") + " " + str(item.get("path") or "")).lower()
            if not all(part in hay for part in kw.split()):
                return False
        return True

    def _emby_filtered(self, items: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        """返回满足当前筛选的 Emby 条目，并为每条注入原始下标 `_idx`。

        `_idx` 始终指向未筛选结果中的位置，渲染 key 与删除定位都基于它，
        因此筛选只改变"显示哪些"，不会让勾选与待删项目错位。
        """
        out: List[Dict[str, Any]] = []
        for i, it in enumerate(items[:100]):
            if self._emby_match(it):
                merged = dict(it)
                merged["_idx"] = i
                out.append(merged)
        return out

    def _emby_filter_active(self) -> bool:
        """判断当前是否存在任何 Emby 细分筛选或关键词搜索。"""
        f = self._emby_filter or {}
        return bool(f.get("emby_status") or f.get("emby_type") or f.get("emby_path")
                    or str(self._emby_search or "").strip())

    def _toggle_group(self, category: str = "", idxs: str = "") -> dict:
        """整组勾选/取消：按分类 + 逗号分隔的原始下标批量切换选中状态。

        与「全选/反选」的区别：只作用于页面上某个折叠组内的子项，
        且组内全部已选时再点即整组取消，符合折叠面板的直觉操作。
        """
        cat = str(category or "").strip().lower()
        if cat not in ("b", "h", "d", "e", "f", "s", "u", "l", "r", "z", "o"):
            return {"success": False, "message": "无效的分类"}
        parsed: List[int] = []
        for piece in str(idxs or "").split(","):
            piece = piece.strip()
            if not piece:
                continue
            try:
                parsed.append(int(piece))
            except ValueError:
                continue
        if not parsed:
            return {"success": False, "message": "缺少分组下标"}
        keys = [f"{cat}:{i}" for i in parsed]
        if all(k in (self._selected or {}) for k in keys):
            for k in keys:
                self._selected.pop(k, None)
        else:
            self._selected = self._selected or {}
            for k in keys:
                self._selected[k] = cat
        return {"success": True, "selected": len(self._selected)}

    def _set_emby_search(self, keyword: str = "") -> dict:
        """设置 Emby 已看/久不看的关键词搜索（空关键词即清除搜索）。

        搜索与细分筛选叠加生效，只改变「显示哪些」，不改动原始结果下标，
        因此勾选与删除定位始终对得上。切换搜索会清空已选中项目，避免
        删除到当前不可见的条目。
        """
        self._emby_search = str(keyword or "").strip()
        self.save_data("emby_search", self._emby_search)
        self._selected = {}
        return {"success": True, "emby_search": self._emby_search}

    def _filter_emby(self, key: str = "", value: str = "") -> dict:
        """切换 Emby 筛选：status / type / path；再次点击同值即取消。

        传入空 key 表示「清除全部筛选」（页面上的「清除筛选」按钮走这条分支）。
        切换后清空已选中项目——筛选后不可见的已选项若残留，会导致删除范围
        超出用户当前看到的范围。
        """
        field = {"status": "emby_status", "type": "emby_type", "path": "emby_path"}.get(str(key or ""))
        # 空 key = 清除全部筛选
        if not field:
            if str(key or "").strip():
                return {"success": False, "message": "无效的筛选类型"}
            self._emby_filter = {}
            self.save_data("emby_filter", self._emby_filter)
            self._selected = {}
            return {"success": True, "emby_filter": self._emby_filter}
        val = str(value or "").strip()
        f = dict(self._emby_filter or {})
        if val and str(f.get(field) or "") == val:
            f[field] = ""  # 再次点击同值取消
        else:
            f[field] = val
        self._emby_filter = f
        self.save_data("emby_filter", self._emby_filter)
        # 切换筛选清空选中，避免删除到当前不可见的条目
        self._selected = {}
        return {"success": True, "emby_filter": self._emby_filter}

    # ==================== 分类视图筛选 ====================

    def _select_category(self, category: str = None, mode: str = "all") -> dict:
        """按分类全选/反选当前可见项目（每类独立，不互相干扰）。

        category: b(断链) / h(硬链) / d(重复) / e(空目录) / f(失败记录) / s(孤儿strm)
                  / u(未整理) / l(库内实体) / r(下载库冗余) / z(零字节) / o(孤儿目录) / w(Emby)
        mode: all(全选) / invert(反选)
        """
        # 白名单必须与 _CATEGORY_PREFIXES 完全一致，否则该类「全选」会被判为无效分类
        if category not in self._CATEGORY_PREFIXES:
            return {"success": False, "message": "无效的分类"}
        keys = self._visible_keys(category)
        if mode == "invert":
            for key in keys:
                if key in self._selected:
                    self._selected.pop(key, None)
                else:
                    self._selected[key] = category
        else:  # all
            for key in keys:
                self._selected[key] = category
        return {"success": True, "selected": len(self._selected)}

    # ==================== 两级删除确认 ====================

    def _resolve_selected_items(self) -> List[dict]:
        """把当前选中的 key 解析为可删除 item 列表。"""
        items: List[dict] = []
        kind_map = {
            "b": ("broken_symlinks", "broken_symlink", "path"),
            "h": ("hardlinks", "hardlink", "path"),
            "d": ("duplicates", "duplicate", "path"),
            "e": ("empty_dirs", "empty_dir", "path"),
            "s": ("orphan_streams", "orphan_stream", "path"),
            "u": ("untransferred", "untransferred", "path"),
            "l": ("library_entity", "library_entity", "path"),
            "r": ("download_duplicate_of_entity", "download_duplicate_of_entity", "path"),
            "z": ("zero_byte", "zero_byte", "path"),
            "o": ("orphan_media_dir", "orphan_media_dir", "path"),
            "w": ("emby_watched", "emby_watched", "item_id"),
        }
        for key, kind in list((self._selected or {}).items()):
            idx = self._key_index(key)
            if kind == "f":
                item = self._item_by_index("failed_transfers", idx)
                if item:
                    items.append({"type": "failed_transfer", "id": item.get("id")})
                continue
            if kind == "w":
                # Emby 观看联动：整条 item 传给删除逻辑（含 path / item_id / title / image）
                item = self._item_by_index("emby_watched", idx)
                if item and item.get("item_id"):
                    merged = dict(item)
                    merged["type"] = "emby_watched"
                    items.append(merged)
                continue
            spec = kind_map.get(kind)
            if not spec:
                continue
            cat, item_type, field = spec
            item = self._item_by_index(cat, idx)
            if item and item.get(field):
                items.append({"type": item_type, field: item.get(field)})
        return items

    def _collect_all_items(self) -> List[dict]:
        """收集当前扫描结果中的全部可删除项。"""
        results = self._scan_results or {}
        items: List[dict] = []
        for it in results.get("broken_symlinks", []):
            items.append({"type": "broken_symlink", "path": it.get("path", "")})
        for it in results.get("hardlinks", []):
            items.append({"type": "hardlink", "path": it.get("path", "")})
        for it in results.get("duplicates", []):
            items.append({"type": "duplicate", "path": it.get("path", "")})
        for it in results.get("empty_dirs", []):
            items.append({"type": "empty_dir", "path": it.get("path", "")})
        for it in results.get("failed_transfers", []):
            items.append({"type": "failed_transfer", "id": it.get("id")})
        for it in results.get("orphan_streams", []):
            items.append({"type": "orphan_stream", "path": it.get("path", "")})
        for it in results.get("untransferred", []):
            items.append({"type": "untransferred", "path": it.get("path", "")})
        for it in results.get("library_entity", []):
            items.append({"type": "library_entity", "path": it.get("path", "")})
        for it in results.get("download_duplicate_of_entity", []):
            items.append({"type": "download_duplicate_of_entity", "path": it.get("path", "")})
        for it in results.get("zero_byte", []):
            items.append({"type": "zero_byte", "path": it.get("path", "")})
        for it in results.get("orphan_media_dir", []):
            items.append({"type": "orphan_media_dir", "path": it.get("path", "")})
        for it in results.get("emby_watched", []):
            merged = dict(it)
            merged["type"] = "emby_watched"
            items.append(merged)
        return [i for i in items if i.get("path") or i.get("id") or i.get("item_id")]

    @staticmethod
    def _sum_items_size(items: List[dict]) -> int:
        """累加待删除项占用的字节数（记录类按 0 计）。

        目录类项目（孤儿媒体目录）需要递归统计子树大小，否则界面上显示的
        "预计释放"会严重偏低，用户对删除影响范围的判断就不可靠了。
        """
        total = 0
        for it in items:
            p = it.get("path")
            if not p:
                continue
            if it.get("type") == "orphan_media_dir":
                try:
                    if os.path.isdir(p):
                        for dirpath, dirnames, filenames in os.walk(p):
                            for f in filenames:
                                try:
                                    total += os.path.getsize(os.path.join(dirpath, f))
                                except OSError:
                                    continue
                    continue
                except OSError:
                    continue
            try:
                total += os.path.getsize(p)
            except OSError:
                try:
                    total += os.lstat(p).st_size
                except OSError:
                    continue
        return total

    def _request_delete(self, data: Optional[dict] = None, mode: str = "selected",
                        immediate: bool = False) -> dict:
        """发起删除请求。

        页面按钮走 GET + 查询参数，mode 与 immediate 从请求字典中读取；
        POST 调用仍可按关键字传入。

        immediate=False：仅计算摘要并进入待确认状态（保留旧的两步流程，供已有
        页面或外部调用继续使用）。
        immediate=True：本次点击即为唯一确认，立即执行删除，不再要求二次确认。

        严谨性不来自确认次数，而来自删除前的实时校验：
        - 保留标记目录（勿删/保种/契约等）强制拒绝；
        - 下载器在册文件（仍在做种/下载）豁免；
        - 未整理资源强制反查 TransferHistory，曾整理过的一律拒绝；
        - 下载库冗余要求媒体库实体副本确实存在，前提不成立即拒绝；
        - 零字节文件删除前复核仍为 0 字节；
        - 孤儿媒体目录删除前复核目录内确无有效视频。
        """
        if mode == "all":
            items = self._collect_all_items()
        else:
            items = self._resolve_selected_items()
        if not items:
            return {"success": False, "message": "没有可删除的项目"}
        size = self._sum_items_size(items)
        if not immediate:
            self._pending_delete = {
                "mode": "all" if mode == "all" else "selected",
                "count": len(items), "size": size, "stage": 1,
            }
            return {"success": True, "count": len(items), "size": size, "stage": 1}

        # 一次确认：直接执行。先清掉任何历史遗留的待确认状态，避免残留状态误导
        self._pending_delete = None
        # 一次性放行令牌：允许删除通过 _delete_item 的确认守卫，执行完立即复位
        self._delete_item_confirmed = True
        try:
            if mode == "all":
                return self._delete_all(silent=True)
            return self._batch_delete_selected(silent=True)
        finally:
            self._delete_item_confirmed = False

    def _advance_delete(self) -> dict:
        """第二步：进入最终确认。"""
        if not self._pending_delete:
            return {"success": False, "message": "没有待确认的删除请求"}
        self._pending_delete["stage"] = 2
        return {"success": True, "stage": 2}

    def _cancel_delete(self) -> dict:
        """取消待确认的删除请求。"""
        self._pending_delete = None
        return {"success": True}

    def _confirm_delete(self) -> dict:
        """最终执行删除。"""
        pending = self._pending_delete
        if not pending:
            return {"success": False, "message": "没有待确认的删除请求"}
        mode = pending.get("mode")
        self._pending_delete = None
        # 一次性放行令牌：允许确认后的单条删除通过 _delete_item 守卫，执行完立即复位
        self._delete_item_confirmed = True
        try:
            if mode == "all":
                return self._delete_all(silent=True)
            return self._batch_delete_selected(silent=True)
        finally:
            self._delete_item_confirmed = False

    # ==================== 批量删除 ====================

    def _batch_delete_selected(self, data: Optional[dict] = None, silent: bool = False) -> dict:
        """删除所有已选中的项目（已修复硬链/重复文件批量删除缺失的 bug）。"""
        if not silent and not self._delete_item_confirmed:
            logger.warning("拒绝未经确认的批量删除")
            return {"success": False, "message": "未经确认流程，已拒绝批量删除"}
        if not self._selected:
            return {"success": False, "message": "没有选中的项目"}
        items = self._resolve_selected_items()
        if not items:
            return {"success": False, "message": "选中的项目已失效"}
        success_count = 0
        fail_count = 0
        type_counter: Dict[str, int] = {}
        type_size: Dict[str, int] = {}
        deleted_names: List[str] = []
        failed: List[str] = []
        # 联动清理与拒删汇总
        agg_scrap = agg_history = agg_dirs = 0
        agg_protected = False
        agg_rejected = 0
        for item in items:
            itype = item.get("type", "")
            # 删除前取文件大小：删除后文件已不存在，无法回溯体积
            type_size[itype] = type_size.get(itype, 0) + self._item_size_of(item)
            res = self._delete_item(item, silent=True)
            rtype = res.get("type") or itype
            name = res.get("name") or os.path.basename(item.get("path") or "") or f"记录 {item.get('id')}"
            if res.get("success"):
                success_count += 1
                type_counter[rtype] = type_counter.get(rtype, 0) + 1
                deleted_names.append(name)
                lc = res.get("linked") or {}
                agg_scrap += lc.get("scrap_cleaned", 0) or 0
                agg_history += lc.get("history_cleaned", 0) or 0
                agg_dirs += lc.get("dirs_cleaned", 0) or 0
                if lc.get("protected"):
                    agg_protected = True
            else:
                fail_count += 1
                failed.append(name)
                if "拒绝" in str(res.get("message", "")):
                    agg_rejected += 1
        self._selected = {}
        total_size = sum(type_size.get(k, 0) for k in type_counter)
        detail_lines = self._build_type_lines(type_counter, type_size)
        if agg_rejected:
            detail_lines.append(f"其中 {agg_rejected} 项因保护规则被拒绝删除")
            if failed:
                detail_lines.append("拒绝项: " + "、".join(self._short_name(n) for n in failed[:8]))
        linked = None
        if not agg_protected and (agg_scrap or agg_history or agg_dirs):
            linked = {
                "scrap_cleaned": agg_scrap,
                "history_cleaned": agg_history,
                "dirs_cleaned": agg_dirs,
                "protected": False,
            }
        elif agg_protected:
            linked = {"scrap_cleaned": 0, "history_cleaned": 0, "dirs_cleaned": 0, "protected": True}
        msg = f"已删除 {success_count} 项" + (f"，失败 {fail_count} 项" if fail_count else "")
        self._notify_result(
            "批量删除完成", msg, fail=bool(fail_count),
            linked_cleanup=linked, size=total_size,
            top_items=[self._short_name(n) for n in deleted_names],
        )
        return {"success": fail_count == 0, "message": msg}

    def _refresh(self) -> dict:
        """刷新视图：以当前缓存重渲染页面（不重新扫描磁盘）。"""
        # 仅返回当前缓存摘要，前端会在 events.click 后重拉 get_page
        summary = (self._scan_results or {}).get("summary", {})
        return {"success": True, "message": "已刷新", "summary": summary}

    # ==================== 选中项辅助 ====================

    @staticmethod
    def _format_size(size_bytes: int) -> str:
        """格式化文件大小为人类可读字符串。"""
        if size_bytes < 1024:
            return f"{size_bytes} B"
        elif size_bytes < 1024 * 1024:
            return f"{size_bytes / 1024:.1f} KB"
        elif size_bytes < 1024 * 1024 * 1024:
            return f"{size_bytes / (1024 * 1024):.1f} MB"
        else:
            return f"{size_bytes / (1024 * 1024 * 1024):.2f} GB"

    @staticmethod
    def _key_index(key: str) -> int:
        """从 key（如 b:3）提取序号。"""
        try:
            return int(str(key).split(":", 1)[1])
        except (ValueError, IndexError):
            return -1

    def _item_by_index(self, category: str, idx: int) -> Optional[dict]:
        """按序号取缓存里某分类的项目（与页面展示顺序一致，仅取前 100）。"""
        items = (self._scan_results or {}).get(category, [])[:100]
        if 0 <= idx < len(items):
            return items[idx]
        return None

    # ==================== 批量明细辅助 ====================

    def _item_size_of(self, item: dict) -> int:
        """按项目类型统计删除前占用字节：目录类递归统计，文件类取实大小。

        必须在删除动作之前调用，删除后无法回溯。断链、失败记录等无体积
        的类型返回 0。
        """
        p = item.get("path")
        if not p:
            return 0
        if item.get("type") == "emby_watched":
            # Emby 条目：path 可能是媒体库文件路径，取其实大小；无 path 时按 0 计
            if not os.path.isfile(p):
                return 0
            try:
                return os.path.getsize(p)
            except OSError:
                return 0
        if item.get("type") == "orphan_media_dir":
            total = 0
            try:
                for dirpath, _dirnames, filenames in os.walk(p):
                    for f in filenames:
                        try:
                            total += os.path.getsize(os.path.join(dirpath, f))
                        except OSError:
                            continue
            except OSError:
                pass
            return total
        try:
            return os.path.getsize(p)
        except OSError:
            return 0

    @staticmethod
    def _type_label(itype: str) -> str:
        """项目类型转中文标签，用于通知里的分类明细。"""
        return {
            "broken_symlink": "断链",
            "hardlink": "硬链接",
            "duplicate": "重复文件",
            "empty_dir": "空目录",
            "failed_transfer": "失败记录",
            "orphan_stream": "孤儿 strm",
            "untransferred": "未整理",
            "zero_byte": "零字节文件",
            "library_entity": "库内实体文件",
            "download_duplicate_of_entity": "下载库冗余",
            "orphan_media_dir": "孤儿媒体目录",
            "emby_watched": "Emby已看/久不看",
        }.get(itype, itype)

    def _build_type_lines(self, type_counter: Dict[str, int], type_size: Dict[str, int]) -> List[str]:
        """把分类计数渲染为通知明细行：分类 数量（体积）。"""
        lines: List[str] = []
        for itype in sorted(type_counter, key=lambda k: -type_counter[k]):
            cnt = type_counter[itype]
            size = type_size.get(itype, 0) or 0
            if size > 0:
                lines.append(f"{self._type_label(itype)} {cnt} 个（{self._format_size(size)}）")
            else:
                lines.append(f"{self._type_label(itype)} {cnt} 个")
        return lines

    @staticmethod
    def _short_name(name: str) -> str:
        """通知里的路径/文件名截断，避免长文件名撑爆消息。"""
        name = str(name or "").strip()
        return name if len(name) <= 60 else name[:57] + "..."

    @staticmethod
    def _top_items(items: List[str], label: str, limit: int = 30) -> List[str]:
        """取前 N 项渲染为通知行，超出部分用省略行收尾。"""
        lines: List[str] = []
        if not items:
            return lines
        lines.append(f"{label}:")
        for it in items[:limit]:
            lines.append("  " + it)
        if len(items) > limit:
            lines.append(f"  … 共 {len(items)} 项")
        return lines

    # ==================== 通知 ====================

    def _notify_result(self, title: str, text: str, fail: bool = False,
                       detail_lines: Optional[List[str]] = None,
                       linked_cleanup: Optional[Dict[str, Any]] = None, size: int = 0,
                       top_items: Optional[List[str]] = None, top_label: str = "已删除") -> None:
        """删除结果推送通知，便于用户确认是否真正生效。

        detail_lines: 分类明细（批量场景）；top_items: 具体删除项列表（可选）。
        """
        try:
            lines = [text]
            if detail_lines:
                lines.extend(detail_lines)
            # 联动清理信息：不随 fail 隐藏——批量场景下可能部分成功部分被拒，
            # 但成功项的联动清理事实必须报出来，否则用户无从判断是否真正清理。
            if linked_cleanup:
                scrap = linked_cleanup.get("scrap_cleaned", 0)
                history = linked_cleanup.get("history_cleaned", 0)
                dirs = linked_cleanup.get("dirs_cleaned", 0)
                src_cnt = linked_cleanup.get("source_file_cleaned", 0)
                src_size = linked_cleanup.get("source_size", 0) or 0
                src_skip = linked_cleanup.get("source_skipped", 0)
                protected = linked_cleanup.get("protected", False)
                if protected:
                    lines.append("⚠️ 部分项在保护期内，联动清理已跳过")
                elif scrap or history or dirs or src_cnt or src_skip:
                    parts = []
                    if src_cnt:
                        parts.append(f"下载源文件 {src_cnt} 个（{self._format_size(src_size)}）")
                    if src_skip:
                        parts.append(f"下载源因保留/排除规则跳过 {src_skip} 个")
                    if scrap: parts.append(f"刮削残留 {scrap} 个")
                    if history: parts.append(f"转移记录 {history} 条")
                    if dirs: parts.append(f"空目录 {dirs} 层")
                    lines.append(f"联动清理: {'、'.join(parts)}")
            # 空间信息：统计的是已成功删除部分的体积，与失败项无关
            if size > 0:
                lines.append(f"释放空间: {self._format_size(size)}")
            # 具体删除项（截断展示，超长列表只列前 N 项）
            if top_items:
                lines.extend(self._top_items(top_items, top_label))
            self.post_message(
                mtype=NotificationType.Plugin,
                title=f"资源清理 - {title}",
                text="\n".join(lines),
            )
        except Exception as err:  # noqa: BLE001
            logger.debug(f"[MediaGarbageCleaner] 通知发送失败（忽略）: {err}")
        # 页面顶部提示独立于通知渠道写入：通知可能被关闭或过滤，但页面上必须
        # 能看到「删除成功/失败」与释放空间，否则删除后界面变化不明显，
        # 用户会误以为「点了没反应」。
        self._set_last_notice(title=title, text=text, size=size, fail=fail,
                              detail_lines=detail_lines, top_items=top_items,
                              top_label=top_label)

    def _set_last_notice(self, title: str, text: str, size: int = 0, fail: bool = False,
                         detail_lines: Optional[List[str]] = None,
                         top_items: Optional[List[str]] = None,
                         top_label: str = "已删除") -> None:
        """记录最近一次删除结果，供详情页顶部显示可见提示条。

        通知渠道可能被关闭或被过滤，页面提示条保证用户必然能看到「删除成功/失败」
        与释放空间，避免把「已删除但界面变化不明显」误判成按钮没反应。
        """
        try:
            lines: List[str] = [text]
            if detail_lines:
                lines.extend(list(detail_lines)[:6])
            if top_items:
                lines.extend(self._top_items(top_items, top_label))
            self._last_notice = {
                "title": title,
                "text": "\n".join([x for x in lines if x]),
                "size_text": self._format_size(size) if size and size > 0 else "",
                "fail": bool(fail),
                "ts": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            }
            self.save_data("last_notice", self._last_notice)
        except Exception as err:  # noqa: BLE001
            logger.debug(f"[MediaGarbageCleaner] 记录页面提示失败（忽略）: {err}")

    def _notice_alert(self) -> Optional[dict]:
        """把最近一次删除结果转为顶部提示条；超过 10 分钟或不存在时返回 None。"""
        notice = self._last_notice
        if not notice or not isinstance(notice, dict):
            return None
        try:
            ts = datetime.strptime(str(notice.get("ts") or ""), "%Y-%m-%d %H:%M:%S")
            if (datetime.now() - ts).total_seconds() > 600:
                return None
        except Exception:
            return None
        fail = bool(notice.get("fail"))
        title = str(notice.get("title") or "")
        body = str(notice.get("text") or "")
        size_text = str(notice.get("size_text") or "")
        head = f"{title}｜{body}" if body else title
        if size_text:
            head = f"{head}（释放 {size_text}）"
        return {
            "component": "VAlert",
            "props": {
                "type": "error" if fail else "success",
                "variant": "flat",
                "density": "comfortable",
                "class": "mb-2",
                "prepend-icon": "mdi-alert-circle-outline" if fail else "mdi-check-circle-outline",
                "title": "最近操作：" + (str(notice.get("ts") or "")),
                "text": head,
            },
        }