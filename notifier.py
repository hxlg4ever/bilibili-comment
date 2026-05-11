# filename: notifier.py
import datetime
import json
import os

import requests

WEBHOOK_CONFIG_FILE = 'webhook_config.txt'
FILTER_USERS_FILE = 'filter_users.txt'
WEBHOOK_DUPLICATE_SENDS = 1


def check_webhook_configured():
    """检查 Webhook 配置文件是否存在且不为空。"""
    if not os.path.exists(WEBHOOK_CONFIG_FILE):
        return False
    try:
        with open(WEBHOOK_CONFIG_FILE, 'r', encoding='utf-8') as f:
            return f.read().strip() != ""
    except Exception:
        return False


def get_filter_users():
    """获取需要筛选的用户列表。返回用户名集合，如果文件为空或不存在则返回空集合。"""
    if not os.path.exists(FILTER_USERS_FILE):
        return set()
    try:
        with open(FILTER_USERS_FILE, 'r', encoding='utf-8') as f:
            lines = f.readlines()
            # 过滤掉空行和注释行（以#开头）
            users = set()
            for line in lines:
                line = line.strip()
                if line and not line.startswith('#'):
                    users.add(line)
            return users
    except Exception:
        return set()


def filter_comments_by_users(comments, filter_users):
    """
    根据用户列表筛选评论。
    如果 filter_users 为空，返回所有评论；
    否则只返回指定用户的评论。
    """
    if not filter_users:
        return comments
    return [c for c in comments if c['user'] in filter_users]


def send_webhook_async(video_title, new_comments, oid=None):
    """
    异步发送 Webhook 通知（供线程池调用）。
    
    参数:
        video_title: 视频标题
        new_comments: 新评论列表（已筛选）
        oid: 视频ID，用于记录已推送评论
    
    返回:
        成功时返回 (pushed_rpids, video_title) 元组，失败返回 None
    """
    result = _do_send_webhook(video_title, new_comments, oid)
    if result:
        return (result, video_title)
    return None


def send_webhook_notification(video_title, new_comments, oid=None, filter_by_user=True):
    """
    格式化新评论信息并将其发送到配置的 Webhook URL（同步版本）。
    
    参数:
        video_title: 视频标题
        new_comments: 新评论列表
        oid: 视频ID，用于记录已推送评论
        filter_by_user: 是否按用户筛选，默认为 True
    
    返回:
        成功推送的评论 rpid 列表，失败返回空列表
    """
    if not check_webhook_configured():
        return []

    # 根据配置筛选用户评论
    if filter_by_user:
        filter_users = get_filter_users()
        if filter_users:
            new_comments = filter_comments_by_users(new_comments, filter_users)
            if not new_comments:
                print(f"  - [通知] 没有匹配筛选用户的评论，跳过推送。")
                return []
            print(f"  - [通知] 筛选后有 {len(new_comments)} 条来自指定用户的评论。")

    return _do_send_webhook(video_title, new_comments, oid)


def _do_send_webhook(video_title, new_comments, oid=None):
    """
    实际执行 Webhook 发送的内部函数。
    
    返回:
        成功推送的评论 rpid 列表，失败返回空列表
    """
    if not new_comments:
        return []
        
    if not check_webhook_configured():
        return []

    with open(WEBHOOK_CONFIG_FILE, 'r', encoding='utf-8') as f:
        webhook_url = f.read().strip()

    # 格式化通知内容 - 评论内容放在最前面，方便手机端通知预览
    message_lines = []
    for comment in new_comments:
        # 清理用户输入中的特殊字符
        user = comment['user'].replace('\n', ' ').replace('\r', ' ')
        message = comment['message'].replace('\n', ' ').replace('\r', ' ')
        # 移除可能导致问题的字符
        user = user.replace('"', "'").replace('\\', '/')
        message = message.replace('"', "'").replace('\\', '/')

        now_str = datetime.datetime.now().strftime('%Y-%m-%d %H:%M:%S')
        comment_block = (
            f"{message}\n"
            f"用户: {user} | {comment['type']}\n"
            f"视频: {video_title}\n"
            f"评论时间: {comment['time'].strftime('%Y-%m-%d %H:%M:%S')}\n"
            f"推送时间: {now_str}\n"
            f"固定提示：111（打板，回封），222（低吸），333（S了）"
        )
        message_lines.append(comment_block)
        message_lines.append("======================================")

    full_message = "\n".join(message_lines).rstrip("======================================\n").rstrip("\n")

    # 根据 URL 判断平台
    if "feishu.cn" in webhook_url or "larksuite.com" in webhook_url:
        payload = {
            "msg_type": "text",
            "content": {
                "text": full_message
            }
        }
    elif "dingtalk.com" in webhook_url:
        payload = {
            "msgtype": "text",
            "text": {
                "content": full_message
            }
        }
    else:
        # 企业微信 / 通用格式
        payload = {
            "msgtype": "text",
            "text": {
                "content": full_message
            }
        }

    # 固定发送两次，降低偶发丢消息的概率
    try:
        json_data = json.dumps(payload, ensure_ascii=False)
        headers = {
            'Content-Type': 'application/json; charset=utf-8'
        }
        for attempt in range(1, WEBHOOK_DUPLICATE_SENDS + 1):
            response = requests.post(
                webhook_url,
                data=json_data.encode('utf-8'),
                headers=headers,
                timeout=10
            )
            response.raise_for_status()
            print(f"  - [通知] Webhook 第 {attempt}/{WEBHOOK_DUPLICATE_SENDS} 次发送成功。")
        
        # 两次都成功后，记录已推送的评论ID
        pushed_rpids = [c['rpid'] for c in new_comments]
        if oid and pushed_rpids:
            import database as db
            db.add_pushed_comments_batch(pushed_rpids, oid)
        
        print(f"  - [通知] Webhook 通知已连续发送 {WEBHOOK_DUPLICATE_SENDS} 次，已记录 {len(pushed_rpids)} 条推送。")
        return pushed_rpids
        
    except requests.exceptions.RequestException as e:
        print(f"  - [错误] 发送 Webhook 通知失败: {e}")
        return []
    except json.JSONEncodeError as e:
        print(f"  - [错误] JSON 编码失败: {e}")
        return []
