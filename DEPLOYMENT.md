# Triển khai bằng Docker Compose

Sau khi cấu hình một lần, chạy ứng dụng và HTTPS bằng:

```sh
docker compose up -d
```

## Chuẩn bị

- VPS Ubuntu/Debian đã cài Docker Engine và Docker Compose plugin.
- Một domain trỏ DNS tới IP VPS; mở cổng TCP `80`, `443` và UDP `443`.
- Đặt các file trong thư mục `bot2` trên VPS. Nếu muốn giữ tài khoản hiện có, sao chép cả `accounts.json`, `message_stats.json`, `acc1.session` và thư mục `sessions` (nếu có). Các file dữ liệu không cần thiết nếu muốn kết nối tài khoản mới sau khi chạy.

## Cấu hình và chạy

Trong thư mục `bot2`, tạo file cấu hình từ mẫu rồi điền thông tin Telegram, domain và mật khẩu quản trị:

```sh
cp .env.example .env
nano .env
```

Đặt `TELEGRAM_API_ID`, `TELEGRAM_API_HASH`, `DOMAIN` và `WEB_PASSWORD` (ít nhất 16 ký tự). Tạo `SESSION_SECRET` bằng:

```sh
openssl rand -hex 32
```

Không chia sẻ hoặc commit file `.env`. Các file tài khoản và session được lưu trong thư mục dự án; session cho phép truy cập tài khoản Telegram.

Khởi động:

```sh
docker compose up -d
```

Mở `https://<DOMAIN>` để đăng nhập. Caddy tự lấy và gia hạn chứng chỉ HTTPS; cổng ứng dụng `8000` chỉ dùng nội bộ Docker. Nếu đang nâng cấp từ phiên bản cũ, ứng dụng tự chuyển `acc1.session` vào `sessions` khi khởi động. Hãy dừng tiến trình cũ hoàn toàn trước khi chạy Compose để tránh SQLite khóa session.

## Quản lý dịch vụ

```sh
docker compose ps
docker compose logs -f app
docker compose restart app
docker compose down
```

`restart: unless-stopped` tự khởi động lại container sau sự cố hoặc khi VPS khởi động lại. `docker compose down` giữ nguyên dữ liệu tài khoản và chứng chỉ.
