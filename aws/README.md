# 譯手通 AWS 版（雲端課期末作品）

學校主機版不受影響；這個資料夾只用在 AWS Learner Lab。

| 檔案 | 用途 |
|---|---|
| `app.py` | 網頁＋API：片段讀私有 S3，翻譯先查 RDS 快取，再問學校 GPU |
| `build_lexicon.py` | 產生只含中正辭典、文化部語料庫、地名庫的詞庫 |
| `setup_ec2.sh` | 安裝一台 EC2，之後做成 AMI 給 Auto Scaling |
| `lambda_function.py` | 定時檢查學校 GPU 是否在線 |
| `auto_trigger.json` | Knee42 即時辨識的切段設定（與學校主機相同） |

動作片段、資料庫密碼、憑證都不在版控裡。
