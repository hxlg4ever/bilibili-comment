# filename: main.py (已更新)
import datetime
import json
import platform  # 导入 platform 模块来判断操作系统
import random  # 用于生成随机间隔
import re
import subprocess
import sys
import threading
import time
import urllib.parse
from concurrent.futures import ThreadPoolExecutor, Future

# 根据操作系统导入不同的模块
if platform.system() == "Windows":
    import msvcrt
else:
    import select

# 导入我们自己的模块
import database as db
import notifier
import bvget  # <-- 导入 bvget 模块
from cookie_pool import CookiePool, wbi_sign  # Cookie 轮换池 + WBI 签名


# --- 核心功能函数 ---

def init_cookie_pool() -> CookiePool:
    """
    初始化 Cookie 池。
    优先从 cookies/ 目录加载多个 Cookie，否则降级读取 bili_cookie.txt。
    如果都没有，尝试调用 login_bilibili.py 自动登录后重试。
    """
    pool = CookiePool(cookies_dir='cookies', fallback_file='bili_cookie.txt')

    if pool.size > 0:
        return pool

    # 没有任何 Cookie，尝试自动登录
    print("提示：没有找到任何可用的 Cookie 文件。")
    print("正在尝试调用 'login_bilibili.py' 进行自动登录...")
    try:
        subprocess.run(
            [sys.executable, 'login_bilibili.py'],
            check=False,
            encoding='utf-8'
        )
        print("登录脚本执行完毕，将重新加载 Cookie。")

        pool = CookiePool(cookies_dir='cookies', fallback_file='bili_cookie.txt')
        if pool.size == 0:
            print("错误：登录后仍然没有可用的 Cookie，请手动检查。")
            sys.exit(1)

        # 登录成功后，自动获取该账号下的所有视频
        print("\n" + "=" * 15)
        print("检测到新登录，尝试自动获取您投稿的所有视频...")

        temp_header = pool.get_any_header()

        all_bvids = bvget.get_all_bvids_from_api()
        if all_bvids:
            print(f"成功获取到 {len(all_bvids)} 个视频，正在添加到监控数据库...")
            added_count = 0
            for bv_id in all_bvids:
                oid, title = get_information(bv_id, temp_header)
                if oid and title:
                    if db.add_video_to_db(oid, bv_id, title):
                        added_count += 1
                time.sleep(0.5)

            if added_count > 0:
                print(f"✅ 成功添加 {added_count} 个新视频到数据库。")
            else:
                print("ℹ️ 所有视频均已存在于数据库中，未添加新视频。")
        else:
            print("⚠️ 未能获取到视频列表，请稍后在菜单中手动添加。")
        print("=" * 15 + "\n")

    except FileNotFoundError:
        print("\n错误：无法在当前目录下找到 'login_bilibili.py'。")
        print("请确保登录脚本与主脚本在同一个文件夹中，或手动创建 Cookie 文件。")
        print("用法：将 Cookie 放入 cookies/ 目录下的 .txt 文件中（支持多个），")
        print("      或者放入 bili_cookie.txt 中（单个）。")
        sys.exit(1)
    except Exception as e:
        print(f"\n错误：在尝试登录并读取 Cookie 时发生意外错误: {e}")
        sys.exit(1)

    return pool


def get_information(bv, header):
    """通过API获取视频的 'oid' (即 'aid') 和视频标题。"""
    print(f"正在获取视频 {bv} 的信息...")
    api_url = f"https://api.bilibili.com/x/web-interface/view?bvid={bv}"
    try:
        resp = requests.get(api_url, headers=header, timeout=5)
        resp.raise_for_status()
        data = resp.json()
        if data.get('code') == 0:
            video_data = data.get('data', {})
            oid = video_data.get('aid')
            title = video_data.get('title')
            if oid and title:
                print(f"  - [API] 成功获取: 【{title.strip()}】")
                return str(oid), title.strip()
    except Exception as e:
        print(f"  - [警告] API请求失败: {e}。")
    print(f"  - [错误] 无法通过 API 获取视频 {bv} 的信息，请检查 BV 号是否正确或 Cookie 是否有效。")
    return None, None


def _fetch_comments_pages(oid, pool, mode, max_pages, collect_top=False):
    """
    按指定 mode 抓取评论分页（使用 Cookie 池轮换请求）。
    
    参数:
        oid: 视频ID
        pool: CookiePool 实例
        mode: 排序模式 (2=按时间, 3=按热度)
        max_pages: 最大抓取页数
        collect_top: 是否收集置顶评论（仅第一次调用时为True）
    
    返回:
        (comments, top_comments, pages_fetched) 元组
    """
    comments = []
    top_comments = []
    page = 1
    mixin_key = pool.get_wbi_mixin_key()
    
    while page <= max_pages:
        params = {
            'oid': oid,
            'type': 1,
            'mode': mode,
            'plat': 1,
            'pn': page,
            'ps': 20,
            'web_location': 1315875,
        }
        
        signed_params = wbi_sign(params, mixin_key)
        url = f"https://api.bilibili.com/x/v2/reply/wbi/main?{urllib.parse.urlencode(signed_params)}"
        
        try:
            header = pool.get_header()  # 自动轮换 Cookie
            response = requests.get(url, headers=header, timeout=10)
            response.raise_for_status()
            comment_data = response.json()
            
            code = comment_data.get('code', 0)
            if code != 0:
                # 限流检测：-412 或其他常见限流码
                if code in (-412, -509, -799):
                    pool.report_limited()
                    if pool.size > 1:
                        print(f"  - [重试] 切换Cookie重试 mode={mode} 第{page}页...")
                        header = pool.get_header(skip_wait=True)
                        response = requests.get(url, headers=header, timeout=10)
                        response.raise_for_status()
                        comment_data = response.json()
                        if comment_data.get('code') != 0:
                            print(f"  - [警告] 重试仍失败: {comment_data.get('message', '未知错误')}")
                            break
                    else:
                        print(f"  - [警告] 被限流且只有1个Cookie，等待后重试...")
                        break
                else:
                    print(f"  - [警告] mode={mode} 第{page}页API响应异常: {comment_data.get('message', '未知错误')}")
                    break
            
            data = comment_data.get('data', {})
            
            # 收集置顶评论（仅在第一页且 collect_top=True 时）
            if page == 1 and collect_top:
                top_replies = data.get('top_replies') or []
                if top_replies:
                    top_comments.extend(top_replies)
                    print(f"  - [信息] 发现 {len(top_replies)} 条置顶评论")
            
            replies = data.get('replies', []) or []
            
            if not replies:
                break
            
            comments.extend(replies)
            
            # 检查是否还有更多评论
            cursor = data.get('cursor', {})
            total_count = cursor.get('all_count', 0)
            if len(comments) >= total_count or cursor.get('is_end', False):
                break
            
            page += 1
            
        except (requests.exceptions.RequestException, json.JSONDecodeError) as e:
            print(f"抓取 oid={oid} mode={mode} 评论时出错（第{page}页）：{e}")
            break
    
    return comments, top_comments, page


def fetch_latest_comments(oid, pool, max_pages=50, quick_mode=False):
    """
    抓取给定视频 oid 的主评论（分页获取，使用 Cookie 池轮换）。
    
    参数:
        oid: 视频ID
        pool: CookiePool 实例
        max_pages: 最大抓取页数（默认50页）
        quick_mode: 快速模式，抓取 mode=3(3页) + mode=2(3页) 的评论
    """
    if not oid: return []
    
    if quick_mode:
        # 快速模式：mode=3 抓3页（热度排序） + mode=2 抓3页（时间排序）
        comments_mode3, top_comments, pages3 = _fetch_comments_pages(
            oid, pool, mode=3, max_pages=3, collect_top=True
        )
        
        comments_mode2, _, pages2 = _fetch_comments_pages(
            oid, pool, mode=2, max_pages=3, collect_top=False
        )
        
        all_comments = comments_mode3 + comments_mode2
        final_comments = top_comments + all_comments

        print(f"  - [信息] 快速模式: mode=3({pages3}页) + mode=2({pages2}页)，共 {len(final_comments)} 条评论（含置顶）")
        
        return final_comments
    else:
        # 全量模式：mode=3 抓取所有页
        all_comments, top_comments, pages = _fetch_comments_pages(
            oid, pool, mode=3, max_pages=max_pages, collect_top=True
        )
        
        final_comments = top_comments + all_comments
        
        if pages > 1:
            print(f"  - [信息] 全量模式: 共抓取 {pages} 页，{len(final_comments)} 条评论（含置顶）")
        
        return final_comments


def fetch_all_sub_replies(oid, root_rpid, pool):
    """获取指定根评论 (root_rpid) 下的所有分页回复（子评论），使用 Cookie 池轮换。"""
    all_replies = []
    page_number = 1
    while True:
        url = f"https://api.bilibili.com/x/v2/reply/reply?oid={oid}&type=1&root={root_rpid}&pn={page_number}&ps=20"
        try:
            header = pool.get_header()  # 自动轮换 Cookie
            response = requests.get(url, headers=header, timeout=5)
            response.raise_for_status()
            data = response.json()
            if data.get('code') == 0 and data.get('data'):
                replies = data['data'].get('replies', [])
                if not replies: break
                all_replies.extend(replies)
                page_number += 1
            elif data.get('code') in (-412, -509, -799):
                pool.report_limited()
                if pool.size > 1:
                    print(f"  - [重试] 子评论切换Cookie重试...")
                    header = pool.get_header(skip_wait=True)
                    response = requests.get(url, headers=header, timeout=5)
                    response.raise_for_status()
                    data = response.json()
                    if data.get('code') == 0 and data.get('data'):
                        replies = data['data'].get('replies', [])
                        if replies:
                            all_replies.extend(replies)
                            page_number += 1
                            continue
                    break
                else:
                    break
            else:
                print(f"  - [警告] 获取子评论时响应异常: {data.get('message', '未知错误')}")
                break
        except (requests.exceptions.RequestException, json.JSONDecodeError) as e:
            print(f"  - [错误] 请求子评论 API (root={root_rpid}) 时失败: {e}")
            break
    return all_replies


# --- 启动菜单与主逻辑 ---

def display_main_menu(pool):
    """显示主菜单并处理用户交互，返回用户选择要监控的视频列表。"""
    header = pool.get_any_header()
    selected_videos = {}

    while True:
        print("\n" + "=" * 20 + " B站评论监控菜单 " + "=" * 20)
        saved_videos = db.get_monitored_videos()
        if not saved_videos:
            print("数据库中没有已保存的视频。请先添加。")
        else:
            print("已保存的视频列表:")
            for i, (oid, bv_id, title) in enumerate(saved_videos):
                print(f"  [{i + 1}] {title} ({bv_id})")

        print("\n操作选项:")
        print("  - 输入数字 (如 1,3) 选择列表中的视频加入本次监控。")
        print("  - 输入 'a' 添加新的视频 BV 号到数据库。")
        print("  - 输入 'r' 移除数据库中的视频。")
        print("  - 输入 's' 开始监控已选择的视频。")
        print("  - 输入 'q' 退出程序。")

        if selected_videos:
            print("\n当前已选择:")
            for data in selected_videos.values():
                print(f"  -> 【{data['title']}】")

        choice = input("\n请输入您的选择: ").strip().lower()

        if choice.replace(',', '').replace(' ', '').isdigit():
            try:
                indices = [int(i.strip()) - 1 for i in choice.split(',')]
                for i in indices:
                    if 0 <= i < len(saved_videos):
                        oid, bv_id, title = saved_videos[i]
                        selected_videos[oid] = {"title": title, "bv_id": bv_id}
                        print(f"已选择: 【{title}】")
                    else:
                        print(f"错误：数字 {i + 1} 无效。")
            except ValueError:
                print("错误：请输入正确的数字格式。")

        elif choice == 'a':
            bv_input = input("请输入要添加的新 BV 号 (多个请用逗号或空格隔开): ").strip()
            bvs = [bv.strip() for bv in re.split(r'[\s,]+', bv_input) if bv.strip()]
            for bv in bvs:
                oid, title = get_information(bv, header)
                if oid and title:
                    if db.add_video_to_db(oid, bv, title):
                        print(f"成功将【{title}】添加到数据库。")
                time.sleep(1)

        elif choice == 'r':
            if not saved_videos: continue
            remove_choice = input("请输入要移除的视频编号: ").strip()
            try:
                idx = int(remove_choice) - 1
                if 0 <= idx < len(saved_videos):
                    oid_to_remove, _, title_to_remove = saved_videos[idx]
                    confirm = input(f"确定要从数据库移除【{title_to_remove}】吗? (y/n): ").lower()
                    if confirm == 'y':
                        if db.remove_video_from_db(oid_to_remove):
                            print(f"已成功移除【{title_to_remove}】。")
                            if oid_to_remove in selected_videos:
                                del selected_videos[oid_to_remove]
                        else:
                            print("移除失败。")
                else:
                    print("错误：无效的编号。")
            except ValueError:
                print("错误：请输入一个数字。")

        elif choice == 's':
            if not selected_videos:
                print("错误：您还没有选择任何要监控的视频。")
            else:
                return list(selected_videos.items())

        elif choice == 'q':
            print("程序退出。")
            sys.exit(0)

        else:
            print("无效的输入，请重新选择。")


def process_comment(reply, parent_user_name=None):
    """
    处理单条评论，返回格式化信息。
    不再在此处写数据库，由调用方批量处理。
    支持图片评论：提取 pictures 字段中的图片URL。
    """
    rpid = reply['rpid_str']

    # 判断回复类型
    if parent_user_name:
        if reply.get('at_details'):
            at_user_name = next(
                (item['uname'] for item in reply['at_details'] if item['mid'] == reply['parent_str']),
                parent_user_name)
            comment_type = f"回复@{at_user_name}"
        else:
            comment_type = f"回复@{parent_user_name}"
    else:
        comment_type = "主评论"

    # 处理评论内容，包含图片
    message = reply['content']['message']
    content = reply.get('content', {})
    pictures = content.get('pictures', [])
    if pictures:
        pic_urls = [pic.get('img_src', '') for pic in pictures if pic.get('img_src')]
        if pic_urls:
            pic_text = '\n'.join([f"[图片] {url}" for url in pic_urls])
            message = f"{message}\n{pic_text}" if message else pic_text

    return {
        "rpid": rpid,
        "user": reply['member']['uname'],
        "message": message,
        "time": datetime.datetime.fromtimestamp(reply["ctime"], tz=datetime.timezone.utc).astimezone(
            datetime.timezone(datetime.timedelta(hours=8))),
        "type": comment_type
    }


def wait_with_manual_trigger(interval_seconds):
    """
    等待指定的秒数（含随机偏移），同时监听用户的 Enter 键以立即触发。
    此版本兼容 Windows 和类 Unix 系统。
    """
    # 添加随机间隔：基础间隔 + 0~20% 的随机偏移，避免被平台判定为爬虫
    random_offset = random.uniform(0, 0.2) * interval_seconds
    actual_interval = max(1, int(interval_seconds + random_offset))  # 确保至少1秒
    
    minutes = actual_interval // 60
    seconds = actual_interval % 60
    wait_message = f"等待 {minutes} 分钟 {seconds} 秒后" if minutes > 0 else f"等待 {seconds} 秒后"

    print(f"\n所有视频检查完毕。{wait_message}进行下一轮检查...（含随机偏移）")
    print("您可以随时按下 [Enter] 键来立即开始下一轮检查。")
    
    interval_seconds = actual_interval  # 使用带随机偏移的实际间隔

    start_time = time.time()
    while time.time() - start_time < interval_seconds:
        # 根据操作系统使用不同的方法检测输入
        if platform.system() == "Windows":
            # msvcrt.kbhit() 是非阻塞的，它会立即返回是否有按键事件
            if msvcrt.kbhit():
                # msvcrt.getch() 会读取按键，我们检查它是否是 Enter (回车符)
                if msvcrt.getch() in [b'\r', b'\n']:
                    print("\n收到手动触发指令，立即开始新一轮检查！")
                    return  # 立即退出等待
        else:  # Linux, macOS, etc.
            # 使用 select，它在这里工作得很好
            readable, _, _ = select.select([sys.stdin], [], [], 0.1)  # 短暂等待0.1秒
            if readable:
                sys.stdin.readline()  # 清空输入缓冲区
                print("\n收到手动触发指令，立即开始新一轮检查！")
                return  # 立即退出等待

        time.sleep(0.1)  # 短暂休眠，避免 CPU 占用过高


def start_monitoring(targets_to_monitor, pool, interval, webhook_enabled):
    """监控选定视频的新评论，包含获取所有子评论的功能（使用 Cookie 池轮换）。"""
    video_targets = {}

    print("\n" + "=" * 20 + " 初始化监控数据 " + "=" * 20)
    for oid, data in targets_to_monitor:
        print(f"正在为【{data['title']}】加载历史记录...")
        video_targets[oid] = {
            "title": data['title'],
            "seen_ids": db.load_seen_comments_for_video(oid),
            "pushed_ids": db.load_pushed_comments_for_video(oid)  # 加载已推送记录
        }
        print(f"-> 加载完成，已记录 {len(video_targets[oid]['seen_ids'])} 条评论，已推送 {len(video_targets[oid]['pushed_ids'])} 条。")

    print(f"\n✅ 准备就绪！开始监控 {len(video_targets)} 个视频。")
    print("=" * 55)

    # 创建线程池用于异步推送 webhook
    executor = ThreadPoolExecutor(max_workers=3, thread_name_prefix="webhook")
    pending_futures = []  # 存储待完成的异步任务
    futures_lock = threading.Lock()  # 保护 pending_futures 的锁

    def on_webhook_complete(future: Future, oid: str, pushed_ids_ref: set):
        """Webhook 推送完成后的回调，在主线程中更新推送状态"""
        try:
            result = future.result()
            if result:
                pushed_rpids, video_title = result
                if pushed_rpids:
                    pushed_ids_ref.update(pushed_rpids)
                    print(f"  - [异步通知] 【{video_title}】推送完成，已更新 {len(pushed_rpids)} 条记录")
        except Exception as e:
            print(f"  - [异步通知] 推送回调出错: {e}")
        finally:
            with futures_lock:
                if future in pending_futures:
                    pending_futures.remove(future)

    def check_pending_futures():
        """检查并处理已完成的异步任务"""
        with futures_lock:
            completed = [f for f in pending_futures if f.done()]
        for f in completed:
            try:
                f.result()  # 触发回调（如果有异常会在这里抛出）
            except Exception:
                pass  # 回调中已处理

    # 预加载筛选用户配置
    filter_users = notifier.get_filter_users()
    if filter_users:
        print(f"已配置用户筛选: {filter_users}")
    else:
        print("未配置用户筛选，将处理所有评论")

    is_first_run = True  # 首次运行标记
    
    while True:
        try:
            now = datetime.datetime.now().strftime('%Y-%m-%d %H:%M:%S')
            
            if is_first_run:
                print(f"\n[{now}] 首次运行，正在全量同步评论数据...")
            else:
                print(f"\n[{now}] 开始新一轮检查...")

            for oid, data in video_targets.items():
                title = data['title']
                seen_ids = data['seen_ids']
                pushed_ids = data['pushed_ids']
                print(f"  -> 正在检查【{title}】...")

                # 首次运行全量抓取，后续快速模式
                latest_comments = fetch_latest_comments(oid, pool, quick_mode=not is_first_run)
                
                # 处理评论：去重 + 抓取子评论 + 用户筛选（如配置）
                seen_in_batch = set()
                filtered_comments = []
                skipped_count = 0
                sub_comment_count = 0
                
                for comment in latest_comments:
                    rpid = comment['rpid_str']
                    if rpid in seen_in_batch:
                        continue  # 跳过重复
                    seen_in_batch.add(rpid)
                    
                    root_user_name = comment['member']['uname']
                    
                    # 处理主评论的用户筛选
                    if filter_users and root_user_name not in filter_users:
                        skipped_count += 1
                    else:
                        filtered_comments.append(process_comment(comment))
                    
                    # 快速模式下抓取该主评论的所有子评论（无论主评论是否符合筛选）
                    rcount = comment.get('rcount', 0)
                    if rcount > 0 and not is_first_run:
                        sub_replies = fetch_all_sub_replies(oid, rpid, pool)
                        for sub_reply in sub_replies:
                            sub_rpid = sub_reply['rpid_str']
                            if sub_rpid in seen_in_batch:
                                continue
                            seen_in_batch.add(sub_rpid)
                            
                            sub_user_name = sub_reply['member']['uname']
                            if filter_users and sub_user_name not in filter_users:
                                skipped_count += 1
                                continue
                            
                            filtered_comments.append(
                                process_comment(sub_reply, parent_user_name=root_user_name)
                            )
                            sub_comment_count += 1
                
                if skipped_count > 0:
                    print(f"  - 跳过 {skipped_count} 条不符合筛选的评论")
                if sub_comment_count > 0:
                    print(f"  - 匹配到 {sub_comment_count} 条符合筛选的子评论")
                
                if not filtered_comments:
                    print(f"  - 无匹配用户的评论")
                    continue
                
                # 批量记录新见到的评论到数据库（只记录符合筛选的）
                new_rpids = [c['rpid'] for c in filtered_comments if c['rpid'] not in seen_ids]
                if new_rpids:
                    db.add_comments_batch(new_rpids, oid)
                    seen_ids.update(new_rpids)

                # 筛选出未推送过的评论
                unpushed_comments = [c for c in filtered_comments if c['rpid'] not in pushed_ids]
                
                if unpushed_comments:
                    # 对评论按时间排序
                    sorted_comments = sorted(unpushed_comments, key=lambda x: x['time'])

                    # 控制台打印
                    print(f"  - 有 {len(sorted_comments)} 条待推送")
                    for c in sorted_comments[:3]:
                        print(f"    [{c['user']}]: {c['message'][:30]}...")

                    # 异步发送 Webhook 通知（不阻塞主流程）
                    if webhook_enabled:
                        # 先标记为待推送（乐观更新），避免重复推送
                        pending_rpids = [c['rpid'] for c in sorted_comments]
                        pushed_ids.update(pending_rpids)
                        
                        # 提交异步任务
                        future = executor.submit(
                            notifier.send_webhook_async,
                            title, sorted_comments, oid
                        )
                        # 添加回调（注意：回调在线程池线程中执行）
                        future.add_done_callback(
                            lambda f, o=oid, p=pushed_ids: on_webhook_complete(f, o, p)
                        )
                        with futures_lock:
                            pending_futures.append(future)
                        print(f"  - [异步] 已提交推送任务，继续处理下一个视频...")
                else:
                    print(f"  - 已全部推送过")
                
                # 顺便检查已完成的异步任务
                check_pending_futures()

                time.sleep(0.5)  # 检查完一个视频后短暂休息

            # 首次运行结束后切换到快速模式
            if is_first_run:
                is_first_run = False
                print("\n✅ 初始化完成！后续将使用快速模式检查（只抓取最新评论）")

            wait_with_manual_trigger(interval)

        except KeyboardInterrupt:
            print("\n程序被用户手动中断 (Ctrl+C)。")
            print("等待异步任务完成...")
            executor.shutdown(wait=True)
            print("再见！")
            break
        except Exception as e:
            # 增加错误类型的打印，方便调试
            print(f"\n[严重错误] 监控循环中发生未知错误 ({type(e).__name__}): {e}")
            print("等待 60 秒后重试...")
            time.sleep(60)


def start_monitoring_sliding(targets_to_monitor, pool, interval, webhook_enabled):
    """
    滑动窗口模式：每 interval 秒启动一轮新检查，不等待上一轮完成。
    多轮可并行运行，共享 Cookie 池和去重状态。
    """
    video_targets = {}
    state_lock = threading.Lock()  # 保护 seen_ids / pushed_ids 的并发访问

    print("\n" + "=" * 20 + " 初始化监控数据 " + "=" * 20)
    for oid, data in targets_to_monitor:
        print(f"正在为【{data['title']}】加载历史记录...")
        video_targets[oid] = {
            "title": data['title'],
            "seen_ids": db.load_seen_comments_for_video(oid),
            "pushed_ids": db.load_pushed_comments_for_video(oid),
        }
        print(f"-> 已记录 {len(video_targets[oid]['seen_ids'])} 条，已推送 {len(video_targets[oid]['pushed_ids'])} 条。")

    print(f"\n✅ 准备就绪！滑动窗口模式，监控 {len(video_targets)} 个视频。")
    print("=" * 55)

    # 预加载筛选用户配置
    filter_users = notifier.get_filter_users()
    if filter_users:
        print(f"已配置用户筛选: {filter_users}")
    else:
        print("未配置用户筛选，将处理所有评论")

    # Webhook 线程池
    webhook_executor = ThreadPoolExecutor(max_workers=3, thread_name_prefix="webhook")

    # 并发轮次管理
    round_counter = [0]
    active_rounds = [0]
    active_lock = threading.Lock()

    def run_single_round(is_first=False):
        """执行一轮监控检查（可在线程中并行运行）。"""
        with active_lock:
            round_counter[0] += 1
            rn = round_counter[0]
            active_rounds[0] += 1
            active = active_rounds[0]

        tag = f"R{rn}"
        now_str = datetime.datetime.now().strftime('%H:%M:%S')

        if is_first:
            print(f"\n[{now_str}] [{tag}] 首次运行，全量同步...")
        else:
            print(f"\n[{now_str}] [{tag}] 开始检查（并行: {active}）")

        try:
            for oid, data in video_targets.items():
                title = data['title']
                print(f"  [{tag}] 检查【{title}】...")

                latest_comments = fetch_latest_comments(oid, pool, quick_mode=not is_first)

                # 处理评论
                seen_in_batch = set()
                filtered_comments = []
                skipped_count = 0
                sub_comment_count = 0

                for comment in latest_comments:
                    rpid = comment['rpid_str']
                    if rpid in seen_in_batch:
                        continue
                    seen_in_batch.add(rpid)

                    root_user_name = comment['member']['uname']

                    if filter_users and root_user_name not in filter_users:
                        skipped_count += 1
                    else:
                        filtered_comments.append(process_comment(comment))

                    # 非首次运行时抓取子评论
                    rcount = comment.get('rcount', 0)
                    if rcount > 0 and not is_first:
                        sub_replies = fetch_all_sub_replies(oid, rpid, pool)
                        for sub_reply in sub_replies:
                            sub_rpid = sub_reply['rpid_str']
                            if sub_rpid in seen_in_batch:
                                continue
                            seen_in_batch.add(sub_rpid)

                            sub_user_name = sub_reply['member']['uname']
                            if filter_users and sub_user_name not in filter_users:
                                skipped_count += 1
                                continue

                            filtered_comments.append(
                                process_comment(sub_reply, parent_user_name=root_user_name)
                            )
                            sub_comment_count += 1

                if skipped_count > 0:
                    print(f"  [{tag}] 跳过 {skipped_count} 条不符合筛选")
                if sub_comment_count > 0:
                    print(f"  [{tag}] 匹配 {sub_comment_count} 条子评论")

                if not filtered_comments:
                    print(f"  [{tag}] 无匹配评论")
                    continue

                # >>> 线程安全区：更新共享状态 <<<
                with state_lock:
                    seen_ids = data['seen_ids']
                    pushed_ids = data['pushed_ids']

                    new_rpids = [c['rpid'] for c in filtered_comments if c['rpid'] not in seen_ids]
                    if new_rpids:
                        db.add_comments_batch(new_rpids, oid)
                        seen_ids.update(new_rpids)

                    unpushed = [c for c in filtered_comments if c['rpid'] not in pushed_ids]
                    if unpushed:
                        # 乐观锁定，防止其他轮次重复推送
                        pending_rpids = [c['rpid'] for c in unpushed]
                        pushed_ids.update(pending_rpids)

                if unpushed:
                    sorted_comments = sorted(unpushed, key=lambda x: x['time'])
                    print(f"  [{tag}] 有 {len(sorted_comments)} 条待推送")
                    for c in sorted_comments[:3]:
                        print(f"    [{c['user']}]: {c['message'][:30]}...")

                    if webhook_enabled:
                        webhook_executor.submit(
                            notifier.send_webhook_async, title, sorted_comments, oid
                        )
                        print(f"  [{tag}] 已提交推送任务")
                else:
                    print(f"  [{tag}] 已全部推送过")

        except Exception as e:
            print(f"  [{tag}] 本轮出错 ({type(e).__name__}): {e}")
        finally:
            with active_lock:
                active_rounds[0] -= 1
            elapsed = datetime.datetime.now().strftime('%H:%M:%S')
            print(f"  [{tag}] 结束 ({elapsed})")

    # ===== 启动流程 =====

    # 1. 首次全量同步（阻塞完成，不并行）
    run_single_round(is_first=True)
    print("\n✅ 初始化完成！进入滑动窗口模式...")

    # 2. 滑动窗口：每 interval 秒尝试启动新一轮（忙则跳过）
    max_concurrent = max(pool.size, 2)  # 最大并行轮次 = Cookie数量
    round_executor = ThreadPoolExecutor(max_workers=max_concurrent, thread_name_prefix="round")

    try:
        while True:
            with active_lock:
                current_active = active_rounds[0]
            if current_active < max_concurrent:
                round_executor.submit(run_single_round)
            else:
                now_str = datetime.datetime.now().strftime('%H:%M:%S')
                print(f"  [{now_str}] 已有 {current_active} 轮进行中（上限{max_concurrent}），跳过本次")
            # 等待 interval 秒，支持 Enter 立即触发
            start_time = time.time()
            while time.time() - start_time < interval:
                if platform.system() == "Windows":
                    if msvcrt.kbhit():
                        if msvcrt.getch() in [b'\r', b'\n']:
                            print("\n手动触发新一轮！")
                            break
                else:
                    readable, _, _ = select.select([sys.stdin], [], [], 0.1)
                    if readable:
                        sys.stdin.readline()
                        print("\n手动触发新一轮！")
                        break
                time.sleep(0.1)

    except KeyboardInterrupt:
        print("\n程序被手动中断 (Ctrl+C)。等待进行中的轮次完成...")
        round_executor.shutdown(wait=True)
        webhook_executor.shutdown(wait=True)
        print("再见！")


def start_continuous_monitoring(targets_to_monitor, pool, fetch_sub=False, webhook_enabled=False):
    """
    双线并行监控：最新(mode=2) + 最热(mode=3) 同时循环扫描所有视频。
    每条线连续取1页/视频，Cookie 池自动节流。无需手动设置间隔。
    """
    video_data = {}
    state_lock = threading.Lock()

    print("\n" + "=" * 20 + " 初始化监控数据 " + "=" * 20)
    for oid, data in targets_to_monitor:
        print(f"加载【{data['title']}】...")
        video_data[oid] = {
            'title': data['title'],
            'seen_ids': db.load_seen_comments_for_video(oid),
            'pushed_ids': db.load_pushed_comments_for_video(oid),
        }
        print(f"  已记录 {len(video_data[oid]['seen_ids'])} 条，已推送 {len(video_data[oid]['pushed_ids'])} 条")

    filter_users = notifier.get_filter_users()
    if filter_users:
        print(f"用户筛选: {filter_users}")

    webhook_executor = ThreadPoolExecutor(max_workers=2, thread_name_prefix="webhook")

    # ── 首次全量同步（标记为已读+已推送，不实际推送） ──
    print("\n首次全量同步（建立基线，不推送）...")
    for oid, vdata in video_data.items():
        title = vdata['title']
        print(f"  全量抓取【{title}】...")
        all_comments = fetch_latest_comments(oid, pool, quick_mode=False)

        all_rpids = [c['rpid_str'] for c in all_comments]
        new_seen = [r for r in all_rpids if r not in vdata['seen_ids']]
        new_pushed = [r for r in all_rpids if r not in vdata['pushed_ids']]

        if new_seen:
            db.add_comments_batch(new_seen, oid)
            vdata['seen_ids'].update(new_seen)
        if new_pushed:
            db.add_pushed_comments_batch(new_pushed, oid)
            vdata['pushed_ids'].update(new_pushed)

        print(f"  【{title}】基线: {len(all_rpids)} 条评论已标记")

    v_count = len(video_data)
    eff = pool.min_interval / max(pool.size, 1)
    cycle_est = v_count * eff
    print(f"\n✅ 初始化完成！")
    print(f"  {v_count}个视频 × 2条线 = {v_count * 2}请求/周期 ≈ {cycle_est * 2:.0f}s/周期")
    print(f"  即每个视频约 {cycle_est * 2:.0f}s 检查一次最新+最热")
    print(f"  子评论: {'开启（仅查新评论）' if fetch_sub else '关闭'}")
    print("  按 Ctrl+C 退出\n")

    # ── 评论处理函数 ──
    def process_page(oid, vdata, comments, line_tag):
        """处理一页评论：去重、筛选、可选子评论、推送。"""
        if not comments:
            return

        title = vdata['title']
        filtered = []
        sub_count = 0

        for comment in comments:
            rpid = comment['rpid_str']
            root_user = comment['member']['uname']

            with state_lock:
                is_new = rpid not in vdata['seen_ids']

            if not filter_users or root_user in filter_users:
                filtered.append(process_comment(comment))

            # 只对新发现的主评论查子回复
            if fetch_sub and is_new and comment.get('rcount', 0) > 0:
                sub_replies = fetch_all_sub_replies(oid, rpid, pool)
                for sub in sub_replies:
                    sub_rpid = sub['rpid_str']
                    sub_user = sub['member']['uname']
                    if not filter_users or sub_user in filter_users:
                        filtered.append(process_comment(sub, parent_user_name=root_user))
                        sub_count += 1

        if not filtered:
            return

        with state_lock:
            new_rpids = [c['rpid'] for c in filtered if c['rpid'] not in vdata['seen_ids']]
            if new_rpids:
                db.add_comments_batch(new_rpids, oid)
                vdata['seen_ids'].update(new_rpids)

            unpushed = [c for c in filtered if c['rpid'] not in vdata['pushed_ids']]
            if unpushed:
                vdata['pushed_ids'].update(c['rpid'] for c in unpushed)

        if new_rpids:
            parts = [f"{len(new_rpids)}条新评论"]
            if sub_count:
                parts.append(f"{sub_count}条子评论")
            now_str = datetime.datetime.now().strftime('%H:%M:%S')
            print(f"  [{now_str}] [{line_tag}]【{title}】发现 {', '.join(parts)}")
            for c in [c for c in filtered if c['rpid'] in new_rpids][:3]:
                print(f"    [{c['user']}]: {c['message'][:40]}...")

        if unpushed and webhook_enabled:
            sorted_c = sorted(unpushed, key=lambda x: x['time'])
            webhook_executor.submit(notifier.send_webhook_async, title, sorted_c, oid)

    # ── 扫描工作线程 ──
    turn_cond = threading.Condition()
    next_mode_turn = 2

    def wait_scan_turn(mode):
        nonlocal next_mode_turn
        with turn_cond:
            while next_mode_turn != mode:
                turn_cond.wait()

    def finish_scan_turn(mode):
        nonlocal next_mode_turn
        with turn_cond:
            next_mode_turn = 3 if mode == 2 else 2
            turn_cond.notify_all()

    def scan_worker(mode, line_name):
        """一条扫描线：循环遍历所有视频，每个视频抓1页。"""
        videos = list(video_data.items())
        cycle = 0
        while True:
            cycle += 1
            for oid, vdata in videos:
                turn_finished = False
                try:
                    wait_scan_turn(mode)
                    comments, top, _ = _fetch_comments_pages(
                        oid, pool, mode=mode, max_pages=1, collect_top=(mode == 3)
                    )
                    finish_scan_turn(mode)
                    turn_finished = True
                    all_c = (top + comments) if mode == 3 else comments
                    process_page(oid, vdata, all_c, line_name)
                except Exception as e:
                    if not turn_finished:
                        finish_scan_turn(mode)
                    print(f"  [{line_name}] 【{vdata['title']}】出错: {e}")

            now_str = datetime.datetime.now().strftime('%H:%M:%S')
            print(f"  [{now_str}] {line_name} 第{cycle}轮完成")

    # ── 启动双线 ──
    t_new = threading.Thread(target=scan_worker, args=(2, "最新"), daemon=True)
    t_hot = threading.Thread(target=scan_worker, args=(3, "最热"), daemon=True)
    t_new.start()
    t_hot.start()

    try:
        while True:
            time.sleep(1)
    except KeyboardInterrupt:
        print("\n程序中断，等待推送完成...")
        webhook_executor.shutdown(wait=True)
        print("再见！")


if __name__ == "__main__":
    try:
        import requests
    except ImportError as e:
        print(f"缺少必要的库: {e.name}。请使用 'pip install {e.name}' 来安装它。")
        sys.exit(1)

    db.init_db()
    pool = init_cookie_pool()
    targets = display_main_menu(pool)

    if targets:
        cc = pool.size
        eff = pool.min_interval / max(cc, 1)
        print(f"\n── Cookie: {cc}个 | 冷却: {pool.min_interval:.0f}s | 翻页间隔: ≈{eff:.1f}s ──")

        # 子评论
        fetch_sub = input("抓取子评论? (y/N): ").strip().lower() == 'y'

        # Webhook
        webhook_enabled = False
        if notifier.check_webhook_configured():
            webhook_enabled = input("启用Webhook通知? (Y/n): ").strip().lower() != 'n'
            print(f"  Webhook: {'✅ 已启用' if webhook_enabled else '❌ 已禁用'}")
        else:
            print("  Webhook: 未配置（如需启用请创建 webhook_config.txt）")

        # 模式选择
        print(f"\n模式:")
        print(f"  [1] 双线并行（最新+最热同时扫描，推荐）")
        print(f"  [2] 顺序模式（一轮完成再下一轮）")
        mode = input("选择（Enter=1）: ").strip()

        if mode == '2':
            interval = int(input(f"轮次间隔（秒，Enter=60）: ").strip() or "60")
            start_monitoring(targets, pool, interval, webhook_enabled)
        else:
            start_continuous_monitoring(targets, pool, fetch_sub, webhook_enabled)

