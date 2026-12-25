# Chạy Telegram Reply Manager trên localhost

Mở PowerShell:

```powershell
cd "C:\Users\son\Desktop\projects\bot_auto_reply\bot2"
python -m pip install -r requirements.txt

$env:TELEGRAM_API_ID = "YOUR_TELEGRAM_API_ID"
$env:TELEGRAM_API_HASH = "YOUR_TELEGRAM_API_HASH"
$env:WEB_PASSWORD = "choose-a-private-password-at-least-16-chars"
$env:SESSION_SECRET = ([guid]::NewGuid().ToString("N") + [guid]::NewGuid().ToString("N"))
$env:COOKIE_SECURE = "false"

python -m uvicorn bot2:app --host 127.0.0.1 --port 8000
```

Lấy Telegram API ID/hash từ cấu hình ứng dụng Telegram của bạn. Mở `http://127.0.0.1:8000` và đăng nhập bằng mật khẩu `WEB_PASSWORD`. Nhấn `Ctrl+C` để dừng service.

Các biến môi trường chỉ tồn tại trong cửa sổ PowerShell hiện tại. Tài khoản, session và thống kê gửi mã được lưu trong `bot2`; không chia sẻ hoặc commit các file dữ liệu đó.

Hướng dẫn chạy 24/7 trên VPS nằm trong [bot2/DEPLOYMENT.md](./bot2/DEPLOYMENT.md).
