# 内置 iOS 微信 WCDB zstd 字典

`ios_msg_dict_5.zdict` 是 iOS 版微信 8.x 用来压缩聊天消息（`Message` 字段）的 zstd 字典，
已解密、解压为明文字典格式。程序在用户没有自行导入字典时自动使用它。

| 项目 | 值 |
|---|---|
| zstd dict_id | `5` |
| 大小 | 102,400 字节 |
| 文件头 | `37 a4 30 ec` |
| MD5 | `c82eb149ab0af44c0ab98d85933ef866` |
| SHA-256 | `6413a19197f497ff9d45b18c5e7c78376b7a1020bcdaec8b5a0e04d03bd21a8c` |

## 来源与校验

- 原始文件：iOS 微信安装包 `Payload/WeChat.app/MsgDict.zstd`（AES-256-CBC 加密，
  密钥为 `md5("WCKey")` 的十六进制 ASCII，IV 全零；解密后是 zstd 帧，再解压一次得到此字典）。
- 本文件取自 <https://github.com/FlyKite/Wepo>（`packages/core/dicts/5.zdict`，提交 `1705beb`）。
- MD5 与 <https://github.com/BlueMatthew/WechatExporter/issues/202> 中逆向微信 8.x 二进制得到的
  `decryptDict:verifyMD5:` 校验值一致；SHA-256 与上游仓库声明一致。

程序加载内置字典时会校验 MD5，文件被改动或损坏时不会使用。
用户通过「备份」页或 `liwechat install-ios-dict` 导入的字典（`~/.liwechat/ios_msg_dict.zstd`）优先于内置字典。

该字典属于微信安装包中的资源文件，仅用于在本机解压用户自己的聊天记录。
