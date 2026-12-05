# 代码签名现状

此版本未附正式签名证书。源码ZIP在Windows本机构建EXE，签名应在最终构建后执行。
正式发布者签名需要证书或签名服务和身份验证，当前没有提供此类身份/密钥。
不通过自签根证书安装或关闭SmartScreen来消除警告。
下载ZIP的信誉警告与启动EXE的警告需根据实际提示区分；仅签EXE不能承诺两者都消失。

[微软 SmartScreen 开发者说明](https://learn.microsoft.com/en-us/windows/apps/package-and-deploy/smartscreen-reputation)：签名与文件信誉共同作用，正规OV/EV签名也可能有新文件信誉提示；自签证书不等于Windows默认信任。
