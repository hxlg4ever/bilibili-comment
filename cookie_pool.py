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

_UA = 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/125.0.0.0 Safari/537.36'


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
      每次调用 get_header() 返回冷却时间最长的 Cookie 对应 header。
      如果所有 Cookie 的冷却时间都不够 min_interval，则等待至可用。
    """

    def __init__(self, cookies_dir='cookies', fallback_file='bili_cookie.txt',
                 min_interval=4.0):
        self._cookies: list[str] = []
        self._last_use: dict[int, float] = {}   # index -> timestamp
        self._penalty: dict[int, float] = {}    # index -> 惩罚解除时间戳
        self._last_request: float = 0            # 全局上次请求时间戳
        self._last_cookie_idx: int = -1          # 上次使用的Cookie索引
        self._lock = threading.Lock()
        self.min_interval = min_interval          # 两次请求之间的实际间隔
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
        print(f"[CookiePool] 共加载 {len(self._cookies)} 个 Cookie，"
              f"理论最短请求间隔 ≈ {self.min_interval / max(len(self._cookies), 1):.1f}s")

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

    def get_header(self, skip_global_wait=False) -> dict:
        """
        获取一个可用的请求 header（自动轮换 Cookie）。

        两次调用之间至少间隔 min_interval 秒，不足则阻塞等待。
        Cookie 轮换策略：优先选择空闲时间最长且未被惩罚的 Cookie。
        skip_global_wait: 为 True 时跳过全局等待（用于限流后立即换Cookie重试）。
        """
        with self._lock:
            if not self._cookies:
                raise RuntimeError("Cookie 池为空，无法发起请求。")

            now = time.time()

            # 全局请求间隔控制
            if not skip_global_wait:
                elapsed = now - self._last_request
                if elapsed < self.min_interval:
                    wait = self.min_interval - elapsed
                    self._lock.release()
                    time.sleep(wait)
                    self._lock.acquire()

            now = time.time()

            # 找空闲时间最长且未被惩罚的 Cookie
            best_idx = -1
            best_idle = -1.0
            for i in range(len(self._cookies)):
                # 跳过正在惩罚中的 Cookie
                if now < self._penalty.get(i, 0):
                    continue
                idle = now - self._last_use.get(i, 0)
                if idle > best_idle:
                    best_idle = idle
                    best_idx = i

            # 如果所有都在惩罚中，挑惩罚最早结束的
            if best_idx == -1:
                earliest_idx = 0
                earliest_end = float('inf')
                for i in range(len(self._cookies)):
                    penalty_end = self._penalty.get(i, 0)
                    if penalty_end < earliest_end:
                        earliest_end = penalty_end
                        earliest_idx = i
                wait = max(0, earliest_end - now)
                if wait > 0:
                    print(f"  - [CookiePool] 所有Cookie均在冷却中，等待 {wait:.0f}s...")
                    self._lock.release()
                    time.sleep(wait)
                    self._lock.acquire()
                best_idx = earliest_idx

            self._last_use[best_idx] = time.time()
            self._last_request = time.time()
            self._last_cookie_idx = best_idx

            return {
                "Cookie": self._cookies[best_idx],
                "User-Agent": _UA,
                "Referer": "https://www.bilibili.com"
            }

    def report_limited(self):
        """
        报告上次使用的 Cookie 被限流，对其施加额外冷却惩罚。
        秒后再调用 get_header(skip_global_wait=True) 可立即获取其他Cookie。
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
            "User-Agent": _UA,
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
