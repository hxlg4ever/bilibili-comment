# filename: cookie_pool.py
"""
Cookie 轮换池 + 动态 WBI 签名密钥管理。

用法：
  pool = CookiePool()          # 自动加载 cookies/ 目录 + bili_cookie.txt
  header = pool.get_header()   # 获取一个冷却时间最长的 Cookie 对应 header
  mixin_key = pool.get_wbi_mixin_key()  # 获取当前 WBI mixin_key（自动缓存 + 刷新）
"""
import glob
import hashlib
import os
import random
import threading
import time
import urllib.parse

import requests

# ============ WBI 签名算法 ============

_MIXIN_KEY_ENC_TAB = [
    46, 47, 18, 2, 53, 8, 23, 32, 15, 50, 10, 31, 58, 3, 45, 35, 27, 43, 5, 49,
    33, 9, 42, 19, 29, 28, 14, 39, 12, 38, 41, 13, 37, 48, 7, 16, 24, 55, 40,
    61, 26, 17, 0, 1, 60, 51, 30, 4, 22, 25, 54, 21, 56, 59, 6, 63, 57, 62, 11,
    36, 20, 34, 44, 52
]

# 静态盐值作为最终兜底（动态获取失败时使用）
_FALLBACK_SALT = "ea1db124af3c7062474693fa704f4ff8"

_UA_LIST = [
    'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/125.0.0.0 Safari/537.36',
    'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36',
    'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/123.0.0.0 Safari/537.36',
    'Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/125.0.0.0 Safari/537.36',
    'Mozilla/5.0 (Windows NT 10.0; Win64; x64; rv:126.0) Gecko/20100101 Firefox/126.0',
]


def _get_mixin_key(orig: str) -> str:
    """对 img_key + sub_key 拼接后做字符重排，取前32位。"""
    return ''.join([orig[i] for i in _MIXIN_KEY_ENC_TAB])[:32]


def wbi_sign(params: dict, mixin_key: str) -> dict:
    """
    对请求参数做 WBI 签名，返回签名后的参数 dict（已包含 wts 和 w_rid）。
    """
    params['wts'] = int(time.time())
    query = urllib.parse.urlencode(sorted(params.items()))
    w_rid = hashlib.md5((query + mixin_key).encode()).hexdigest()
    params['w_rid'] = w_rid
    return params


class CookiePool:
    """
    Cookie 轮换池。

    加载策略：
      1. cookies/ 目录下所有 .txt 文件（每个文件一行 Cookie）
      2. 若 cookies/ 为空或不存在，降级读取 bili_cookie.txt

    轮换策略：
      统一调度所有请求，按 min_interval / Cookie 数量的节奏平滑放行。
      每个 Cookie 仍保持独立的 min_interval 冷却。
    """

    def __init__(self, cookies_dir='cookies', fallback_file='bili_cookie.txt',
                 min_interval=6.0):
        self._cookies: list[str] = []
        self._last_use: dict[int, float] = {}   # index -> 上次使用时间戳
        self._penalty: dict[int, float] = {}    # index -> 惩罚解除时间戳
        self._last_cookie_idx: int = -1           # 上次使用的Cookie索引
        self._next_request_time: float = 0.0      # 全局下一个请求时间槽
        self._smooth_jitter_max = 0.2             # 平滑节奏随机抖动上限
        self._lock = threading.Lock()
        self.min_interval = min_interval          # 每个 Cookie 自身的冷却时间
        self._rate_limit_penalty = 30.0           # 被限流的Cookie额外冷却时间30s

        # WBI 缓存
        self._mixin_key: str | None = None
        self._mixin_key_expire: float = 0        # 缓存过期时间戳
        self._wbi_cache_ttl = 3600               # 缓存1小时
        self._wbi_lock = threading.Lock()

        self._load_cookies(cookies_dir, fallback_file)

    # ---------- Cookie 管理 ----------

    def _load_cookies(self, cookies_dir: str, fallback_file: str):
        """从目录和/或单个文件加载 Cookie。"""
        loaded = []

        # 优先从 cookies/ 目录加载
        if os.path.isdir(cookies_dir):
            for path in sorted(glob.glob(os.path.join(cookies_dir, '*.txt'))):
                basename = os.path.basename(path).lower()
                if basename.startswith('readme'):
                    continue
                cookie = self._read_cookie_file(path)
                if cookie:
                    loaded.append(cookie)
                    print(f"[CookiePool] 已加载: {os.path.basename(path)}")

        # 如果目录没有任何 Cookie，降级读取 bili_cookie.txt
        if not loaded:
            cookie = self._read_cookie_file(fallback_file)
            if cookie:
                loaded.append(cookie)
                print(f"[CookiePool] 已加载降级文件: {fallback_file}")

        if not loaded:
            print("[CookiePool] 警告：没有找到任何可用的 Cookie 文件！")

        self._cookies = loaded
        smooth_interval = self.min_interval / max(len(self._cookies), 1)
        print(f"[CookiePool] 共加载 {len(self._cookies)} 个 Cookie，"
              f"平滑请求间隔 ≈ {smooth_interval:.1f}~{smooth_interval + self._smooth_jitter_max:.1f}s")

    @staticmethod
    def _read_cookie_file(path: str) -> str | None:
        """读取单个 Cookie 文件，返回 Cookie 字符串或 None。"""
        if not os.path.exists(path):
            return None
        try:
            with open(path, 'r', encoding='utf-8') as f:
                cookie = f.read().strip()
                return cookie if cookie else None
        except Exception:
            return None

    @property
    def size(self) -> int:
        """池中 Cookie 数量。"""
        return len(self._cookies)

    def get_header(self, skip_wait=False) -> dict:
        """
        获取一个可用的请求 header（自动轮换 Cookie）。

        每个 Cookie 独立计时：同一 Cookie 两次请求之间至少间隔 min_interval 秒。
        如果有多个 Cookie，全局请求按 min_interval / cookie_count 平滑排队。
        skip_wait: 为 True 时跳过等待（用于限流后立即换Cookie重试）。
        """
        with self._lock:
            if not self._cookies:
                raise RuntimeError("Cookie 池为空，无法发起请求。")

            now = time.time()
            base_interval = self.min_interval / max(len(self._cookies), 1)
            request_at = now if skip_wait else max(now, self._next_request_time)

            best_idx = 0
            best_request_at = float('inf')
            cookie_count = len(self._cookies)

            # 从上次使用的下一个 Cookie 开始找，避免并发时某条扫描线长期抢同一个账号。
            for offset in range(cookie_count):
                i = (self._last_cookie_idx + 1 + offset) % cookie_count
                last_use = self._last_use.get(i, 0)
                cookie_ready_at = max(last_use + self.min_interval, self._penalty.get(i, 0))
                candidate_at = max(request_at, cookie_ready_at)
                if candidate_at < best_request_at:
                    best_request_at = candidate_at
                    best_idx = i

            # 预订请求时间槽和 Cookie，防止其他线程醒来后抢同一个冷却窗口。
            self._last_use[best_idx] = best_request_at
            self._last_cookie_idx = best_idx
            if not skip_wait:
                jitter = random.uniform(0, self._smooth_jitter_max)
                self._next_request_time = best_request_at + base_interval + jitter

            wait = best_request_at - now
            cookie = self._cookies[best_idx]

        if wait > 0:
            time.sleep(wait)

        return {
            "Cookie": cookie,
            "User-Agent": random.choice(_UA_LIST),
            "Referer": "https://www.bilibili.com"
        }

    def report_limited(self):
        """
        报告上次使用的 Cookie 被限流，对其施加额外冷却惩罚。
        秒后再调用 get_header(skip_wait=True) 可立即获取其他Cookie。
        """
        with self._lock:
            idx = self._last_cookie_idx
            if idx >= 0:
                self._penalty[idx] = time.time() + self._rate_limit_penalty
                remaining = len(self._cookies) - sum(
                    1 for i in range(len(self._cookies))
                    if time.time() < self._penalty.get(i, 0)
                )
                print(f"  - [CookiePool] Cookie#{idx+1} 被限流，冷却 {self._rate_limit_penalty:.0f}s"
                      f"（剩余可用: {remaining}/{len(self._cookies)}）")

    def get_any_header(self) -> dict:
        """获取任意一个 header（不计入冷却，用于非频繁请求如获取视频信息）。"""
        if not self._cookies:
            raise RuntimeError("Cookie 池为空。")
        return {
            "Cookie": self._cookies[0],
            "User-Agent": random.choice(_UA_LIST),
            "Referer": "https://www.bilibili.com"
        }

    def get_first_cookie(self) -> str:
        """返回第一个 Cookie 字符串（用于兼容 bvget 等需要原始 Cookie 的模块）。"""
        if not self._cookies:
            raise RuntimeError("Cookie 池为空。")
        return self._cookies[0]

    # ---------- WBI 密钥管理 ----------

    def get_wbi_mixin_key(self) -> str:
        """
        获取 WBI mixin_key（自动缓存，过期后刷新）。
        如果动态获取失败则使用静态兜底盐值。
        """
        with self._wbi_lock:
            now = time.time()
            if self._mixin_key and now < self._mixin_key_expire:
                return self._mixin_key

            # 尝试动态获取
            mixin_key = self._fetch_wbi_mixin_key()
            if mixin_key:
                self._mixin_key = mixin_key
                self._mixin_key_expire = now + self._wbi_cache_ttl
                print(f"[WBI] 动态密钥获取成功，已缓存（有效期 {self._wbi_cache_ttl}s）")
                return self._mixin_key

            # 降级使用静态盐值
            if self._mixin_key:
                print("[WBI] 动态获取失败，继续使用上次缓存的密钥")
                self._mixin_key_expire = now + 300  # 5分钟后再试
                return self._mixin_key

            print(f"[WBI] 动态获取失败，使用静态兜底盐值")
            self._mixin_key = _FALLBACK_SALT
            self._mixin_key_expire = now + 300
            return self._mixin_key

    def _fetch_wbi_mixin_key(self) -> str | None:
        """从 B站 API 动态获取 WBI 密钥。"""
        try:
            header = self.get_any_header()
            url = "https://api.bilibili.com/x/web-interface/nav"
            resp = requests.get(url, headers=header, timeout=10)
            data = resp.json()

            if data.get('code') != 0:
                print(f"[WBI] API 返回错误: {data.get('message')}")
                return None

            wbi_img = data.get('data', {}).get('wbi_img', {})
            img_url = wbi_img.get('img_url', '')
            sub_url = wbi_img.get('sub_url', '')

            if not img_url or not sub_url:
                return None

            img_key = img_url.rsplit('/', 1)[-1].split('.')[0]
            sub_key = sub_url.rsplit('/', 1)[-1].split('.')[0]
            return _get_mixin_key(img_key + sub_key)

        except Exception as e:
            print(f"[WBI] 获取密钥异常: {e}")
            return None
