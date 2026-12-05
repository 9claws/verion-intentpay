# Публичный стенд на Ubuntu VPS

Сервер REG.Cloud `195.19.27.215` подготовлен со слов владельца. Публичный домен, доверенный сертификат и сам релиз ещё предстоит установить после согласования. FastAPI отдаёт API и готовые файлы React на loopback, Caddy обслуживает единый HTTPS-адрес. На VPS не нужен Node.js.

Caddy 2.6.2 совместим с шаблоном в репозитории. Директива `request_body` появилась в 2.10.0. Вместо неё приложение ограничивает размер тела запроса 32 КиБ до обработки маршрута, в том числе при передаче частями. Превышение даёт HTTP 413. [Документация Caddy](https://caddyserver.com/docs/caddyfile/directives/request_body)

## 1. Соберите и перенесите релиз

В обычном Ubuntu из корня проекта соберите браузерные файлы и перенесите архив от имени своего SSH-администратора:

```bash
npm --prefix frontend ci --ignore-scripts --no-audit --no-fund
npm --prefix frontend test
npm --prefix frontend run build
uv run --locked python -m unittest discover -s tests -v
bash deploy/package_release.sh /tmp/intentpay-release.tar.gz
tar -tzf /tmp/intentpay-release.tar.gz
scp /tmp/intentpay-release.tar.gz ВАШ_SSH_ПОЛЬЗОВАТЕЛЬ@195.19.27.215:~/intentpay-release.tar.gz
```

Архив формируется по явному списку файлов. Рабочие файлы окружения, локальные базы, исходные логи, снимки MCP, `.git`, `.venv` и `node_modules` в него не входят. Перед упаковкой выполняется проверка браузерных файлов на наличие известных ключей из окружения.

## 2. Установите приложение на VPS

В SSH-сессии администратора:

```bash
sudo tar -xzf "$HOME/intentpay-release.tar.gz" -C /opt/intentpay --no-same-owner
cd /opt/intentpay
sudo install -d -o intentpay -g intentpay -m 0755 /opt/intentpay/.python /opt/intentpay/.venv
UV_BIN=$(command -v uv)
sudo install -m 0755 "$UV_BIN" /usr/local/bin/intentpay-uv
sudo -u intentpay env UV_PYTHON_INSTALL_DIR=/opt/intentpay/.python UV_CACHE_DIR=/tmp/intentpay-uv \
  /usr/local/bin/intentpay-uv python install 3.12.16
sudo -u intentpay env UV_PYTHON_INSTALL_DIR=/opt/intentpay/.python UV_CACHE_DIR=/tmp/intentpay-uv \
  /usr/local/bin/intentpay-uv sync --locked --managed-python --python 3.12.16
sudo install -d -m 0750 /etc/intentpay
sudo test -e /etc/intentpay/intentpay.env || sudo install -m 0600 deploy/intentpay.env.example /etc/intentpay/intentpay.env
sudoedit /etc/intentpay/intentpay.env
```

Укажите `LLM_BASE_URL=https://ai.reg.cloud/v1`, `LLM_MODEL=deepseek-v4.1-flash` и значение `LLM_API_KEY` непосредственно в файле на сервере. Оставьте `INTENTPAY_PUBLIC_DEMO=1`, `INTENTPAY_ENABLE_PAYMENTS=0`, `INTENTPAY_DEMO_PAYMENT_LIMIT=0` и пустую привязку ЮKassa. Демокаталоги Studio Sound и Brew Supply существуют внутри приложения. В наличии один конкурсный тестовый магазин ЮKassa.

Допустимый диапазон `INTENTPAY_DEMO_PAYMENT_LIMIT` — от 0 до 50 попыток создания платежа на стенд в сутки. Ненулевое значение требует отдельного разрешения владельца и настроенной платёжной привязки для Studio Sound. Ограничения на одну попытку в сессии и сумму до 25 000 ₽ на заказ действуют при любом ненулевом лимите.

```bash
sudo install -m 0644 deploy/intentpay.service /etc/systemd/system/intentpay.service
sudo systemctl daemon-reload
sudo systemctl enable intentpay
sudo systemctl restart intentpay
sudo systemctl status intentpay --no-pager
curl -fsS http://127.0.0.1:8000/health
/opt/intentpay/.venv/bin/python deploy/smoke.py http://127.0.0.1:8000
```

SQLite хранится вне релиза в `/var/lib/intentpay`. Systemd перезапускает приложение при сбое. Диагностика: `sudo journalctl -u intentpay -n 80 --no-pager`.

## 3. Настройте DNS, Caddy и внешний доступ

Создайте A-запись выбранного домена на `195.19.27.215`. Убедитесь, что она открывается извне, а 80 и 443 доступны. Скопируйте блок из `/opt/intentpay/deploy/Caddyfile` в конфигурацию Caddy, заменив `intentpay.example.com` своим доменом. Сохраните остальные блоки, если сервер обслуживает другие сайты. Caddy автоматически получит и будет продлевать публичный сертификат при корректном DNS. [Условия автоматического HTTPS](https://caddyserver.com/docs/automatic-https)

```bash
sudoedit /etc/caddy/Caddyfile
sudo caddy validate --config /etc/caddy/Caddyfile --adapter caddyfile
sudo systemctl enable --now caddy
sudo systemctl reload caddy
sudo journalctl -u caddy -n 50 --no-pager
```

С внешней машины в корне локального проекта:

```bash
read -rp 'Публичный домен IntentPay: ' INTENTPAY_DOMAIN
curl -fsS "https://$INTENTPAY_DOMAIN/health"
uv run --locked python deploy/smoke.py "https://$INTENTPAY_DOMAIN"
```

Smoke-проверка открывает демо без учётных данных, проверяет браузерные файлы, изоляцию и актуальность цены. Ссылку для жюри передавайте после успешной проверки доверенного HTTPS и сценария в браузере.

## GitHub

Публикуйте только согласованные исходники, lock-файлы, автоматические тесты, инструкции и пример окружения. Проверьте индекс через `git diff --cached --stat` и `git diff --cached`. Рабочие файлы окружения, клиентские данные и снимок MCP исключаются. Создание репозитория, commit, push и изменение видимости требуют подтверждения владельца.
