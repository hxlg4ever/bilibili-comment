将多个B站账号的 Cookie 分别存放在此目录下的 .txt 文件中。
每个文件包含一个完整的 Cookie 字符串（一行即可）。

文件命名示例：
  cookie_1.txt   -> 第1个账号的Cookie
  cookie_2.txt   -> 第2个账号的Cookie
  cookie_3.txt   -> 第3个账号的Cookie

程序会自动加载此目录下所有 .txt 文件。
如果此目录为空，会降级读取上级目录的 bili_cookie.txt。

注意：Cookie 数量越多，轮换间隔越短。
  1个Cookie -> 每次请求间隔约6秒
  2个Cookie -> 每次请求间隔约3秒
  3个Cookie -> 每次请求间隔约2秒
