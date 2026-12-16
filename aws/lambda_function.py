"""定時檢查學校 GPU 主機是否在線，回報給譯手通 API 寫進 RDS。

放在 VPC 外：能連外網檢查學校主機，又不必為了連 RDS 付 NAT Gateway 的錢。
"""
import json
import os
import ssl
import urllib.request

import boto3

secrets = boto3.client("secretsmanager")


def check(url):
    request = urllib.request.Request(url, headers={"User-Agent": "SignBridge-AWS/1.0"})
    try:
        with urllib.request.urlopen(request, timeout=10) as response:
            data = json.loads(response.read())
        online = data.get("status") == "ok"
        return online, f"model={data.get('model')}" if online else "模型未就緒"
    except (OSError, ValueError) as error:
        return False, f"{type(error).__name__}: {error}"[:200]


def lambda_handler(event, context):
    online, detail = check(os.environ["SCHOOL_HEALTH_URL"])
    print(json.dumps({"school_gpu_online": online, "detail": detail}, ensure_ascii=False))
    token = secrets.get_secret_value(SecretId="signbridge/status-token")["SecretString"]
    # 負載平衡器用自簽憑證，所以只信任隨程式一起打包的那一張
    tls = ssl.create_default_context(cafile="alb.pem")
    request = urllib.request.Request(
        os.environ["API_URL"].rstrip("/") + "/internal/gpu-status",
        data=json.dumps({"online": online, "detail": detail}).encode(),
        headers={"Content-Type": "application/json", "X-Status-Token": token}, method="POST")
    with urllib.request.urlopen(request, timeout=10, context=tls) as response:
        saved = json.loads(response.read())
    return {"online": online, "detail": detail, **saved}
