# markOracleFreeVPSScript

为 Oracle Cloud Always Free Linux 实例提供可定时运行的 CPU 负载。脚本用 Python 标准库采样整机 CPU，扣除自身工作进程的占用，再根据业务负载调整计算量。

## 默认行为

- 每天按服务器本地时间在 02:00 和 05:00 开始，每次最多运行 60 分钟。其余时间只采样。
- 每 5 秒调整一次，目标是整机 CPU 使用率约 30%。业务负载升高时，脚本减少自身占用。
- 最近 7 天有效记录覆盖至少 95%，且至少有 706 分钟的平均 CPU 使用率达到 22% 时，暂停补负载。历史记录保存在本机 SQLite 数据库中。

这些数值是脚本采用的本地估算参数。实际效果可对照 OCI 控制台的 CPU 曲线和 [Oracle 空闲实例规则](https://docs.oracle.com/en-us/iaas/Content/FreeTier/freetier_topic-Always_Free_Resources.htm#compute__idleinstances) 核查。

## 安装与运行

需要 Linux、Python 3.8 或更高版本，以及 systemd。从仓库目录运行以下命令。

```sh
sudo install -Dm644 oci_keepalive.py /usr/local/lib/oci-keepalive/oci_keepalive.py
sudo install -m644 oci-keepalive.service /etc/systemd/system/oci-keepalive.service
sudo systemctl daemon-reload
sudo systemctl enable --now oci-keepalive.service
```

查看最近的运行记录。

```sh
journalctl -u oci-keepalive.service -n 30
```

停止服务并取消开机自启。

```sh
sudo systemctl disable --now oci-keepalive.service
```
