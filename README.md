# ARSENIY PeDoFile Telegram Bot

Telegram-бот, который:
1) принимает **PDF**,
2) принимает **изображение печати** (PNG/JPG, желательно PNG с прозрачностью),
3) принимает **инструкцию размещения**,
4) отправляет инструкцию в **GPT** для получения точных параметров (JSON),
5) **локально** накладывает печать на PDF и возвращает **готовый PDF**.

## Возможности

- Приём PDF (как документ)
- Приём печати:
  - фото (будет скачано как JPG)
  - картинка-документ `image/*` (PNG/JPG/WebP)
- Размещение печати:
  - по якорю (справа снизу/слева снизу/сверху и т.д.) + отступ
  - по абсолютным координатам `x_mm/y_mm` (от верхнего левого угла)
  - по размеру `width_mm` или `height_mm` (с сохранением пропорций)
- Обработка PDF выполняется **у вас** (PyMuPDF), GPT используется только для парсинга инструкции.

## Технологии

- Python 3.11+
- `python-telegram-bot` (async)
- `PyMuPDF` (fitz) для редактирования PDF
- OpenAI Responses API (`openai` Python SDK)
- `.env` через `python-dotenv`

## Требования

- Python 3.11+
- Telegram Bot Token (BotFather)
- OpenAI API Key

## Быстрый запуск (локально)

### 0) Установить Python
#### Установить Python 3 + pip + venv
```bash
sudo apt update
sudo apt install -y python3 python3-pip python3-venv
```
#### Проверить версии
```bash
python3 --version
pip3 --version
```

### 1) Установить зависимости
```bash
cd /путь/к/папке/где/лежит/main.py #Перейти в папку с ботом
python3 -m venv .venv #Установить окружение
source .venv/bin/activate #Активировать окружение
pip install -r requirements.txt #Установить зависимости
```
### 2) Создать .env рядом с main.py
#### Через nano
```bash
nano .env
```
Вставьте содержимое:
```bash
TELEGRAM_BOT_TOKEN=123456:ABC...
OPENAI_API_KEY=sk-...
OPENAI_MODEL=gpt-5
```
В nano:
Сохранить: Ctrl + O → Enter
Выйти: Ctrl + X

#### Командной строкой
```bash
cat > .env <<'EOF'
TELEGRAM_BOT_TOKEN=123456:ABC...
OPENAI_API_KEY=sk-...
OPENAI_MODEL=gpt-5
EOF
```
#### Проверка, что файл создан
```bash
ls -la
```
### 3) Запустить
```bash
python main.py
```
### 4) Проверить в Telegram
- Откройте бота
- /start
- Отправьте PDF
- Отправьте картинку печати
- Напишите инструкцию (например: стр 1 справа снизу отступ 10мм ширина 40мм)