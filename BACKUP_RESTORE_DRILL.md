# 数据库备份恢复演练报告

日期：2026-12-01（P0-6 修复后首次演练）
备份记录：`pixelscribe-db-20261201-154349.sql.gz`（38,531,968 字节，sha256 已校验）
恢复目标：演练库 `pixelscribe_restore_drill`（生产库全程未动，演练后已删除）

## 背景

- 2026-12-01 之前备份连续失败 118 次，无人发现：原因一是服务器未安装
  `pg_dump`；原因二是管理后台备份设置里存的 R2 密钥是已轮换掉的旧密钥，
  上传 R2 时 401 Unauthorized。
- 本次修复：服务器安装 postgresql-client-18（pg_dump/psql 18.7，与服务端
  PG 18.0 匹配）；备份设置里的 R2 密钥同步为当前 .env 中的有效密钥；
  备份失败改为直接发邮件报警（6 小时冷却），启动时预检 pg_dump。

## 演练步骤

1. 从 R2 下载最新已完成备份，sha256 与备份记录一致。
2. 新建演练库并用 `psql -v ON_ERROR_STOP=1` 恢复，退出码 0。
3. 逐表比对行数（生产库 vs 演练库）。
4. 删除演练库与临时文件。

## 比对结果（全部一致）

| 表 | 生产库 | 演练库 |
| --- | --- | --- |
| users | 93 | 93 |
| tasks | 665 | 665 |
| conversations | 667 | 667 |
| conversation_messages | 1577 | 1577 |
| image_assets | 917 | 917 |
| file_assets | 2638 | 2638 |
| credit_transactions | 425 | 425 |
| audit_log | 0 | 0 |
| backup_records | 122 | 122 |
| system_settings | 18 | 18 |
| ai_models | 13 | 13 |

## 结论

备份可恢复，数据完整。定时备份每天 02:00（北京时间）运行，失败时直接
发邮件报警。建议每季度重复一次本演练。
