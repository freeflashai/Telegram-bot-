import os
import logging
import asyncio
import datetime
import textwrap
from io import BytesIO
from typing import Dict, List

# External Libraries
import google.generativeai as genai
from PIL import Image, ImageDraw, ImageFont
from flask import Flask, request
from dotenv import load_dotenv

# Telegram imports
from telegram import Update, constants
from telegram.ext import (
    Application,
    CommandHandler,
    MessageHandler,
    filters,
    ContextTypes,
)

# Load environment variables
load_dotenv()

# Configuration
TELEGRAM_TOKEN = os.getenv("TELEGRAM_TOKEN")
GEMINI_API_KEY = os.getenv("GEMINI_API_KEY")
WEBHOOK_URL = os.getenv("WEBHOOK_URL")  # e.g., https://your-app.onrender.com
PORT = int(os.getenv("PORT", 8080))

# AI Setup
genai.configure(api_key=GEMINI_API_KEY)
model = genai.GenerativeModel('gemini-2.0-flash-preview-09-2025')

# Logger
logging.basicConfig(
    format='%(asctime)s - %(name)s - %(levelname)s - %(message)s', level=logging.INFO
)
logger = logging.getLogger(__name__)

# Simple In-memory storage for rate limiting
# Format: { user_id: { "date": "YYYY-MM-DD", "count": 0 } }
user_usage: Dict[int, Dict] = {}

# --- Image Generation Logic ---

def create_handwritten_pages(text: str) -> List[BytesIO]:
    """
    Converts text into one or more notebook-style images.
    """
    # Page Settings
    WIDTH, HEIGHT = 800, 1000
    BG_COLOR = (255, 255, 255)  # White
    MARGIN_LEFT = 80
    MARGIN_RIGHT = 40
    MARGIN_TOP = 60
    LINE_SPACING = 30
    BLUE_INK = (30, 50, 150)    # Dark blue ink
    RED_MARGIN = (220, 50, 50)  # Margin line color
    RULED_LINE = (230, 230, 230) # Soft grey for ruled lines

    # Load font (Defaulting to a built-in one for compatibility, 
    # but in production, you'd use a .ttf handwriting font)
    try:
        # Try to load a system font or a provided ttf
        font = ImageFont.load_default(size=20)
    except:
        font = ImageFont.load_default()

    lines = []
    # Wrap text to fit the page width
    available_width = WIDTH - MARGIN_LEFT - MARGIN_RIGHT
    
    # Calculate approx chars per line based on font size (approx 10px per char for default)
    # Better to use font.getlength() for precise wrapping if using custom TTF
    for paragraph in text.split('\n'):
        if not paragraph.strip():
            lines.append("")
            continue
        wrapped = textwrap.wrap(paragraph, width=int(available_width / 10))
        lines.extend(wrapped)

    pages = []
    current_line_idx = 0
    max_lines_per_page = (HEIGHT - MARGIN_TOP - 40) // LINE_SPACING

    while current_line_idx < len(lines):
        img = Image.new('RGB', (WIDTH, HEIGHT), color=BG_COLOR)
        draw = ImageDraw.Draw(img)

        # Draw Ruled Lines
        for y in range(MARGIN_TOP, HEIGHT, LINE_SPACING):
            draw.line([(0, y), (WIDTH, y)], fill=RULED_LINE, width=1)
        
        # Draw Red Vertical Margin
        draw.line([(MARGIN_LEFT - 5, 0), (MARGIN_LEFT - 5, HEIGHT)], fill=RED_MARGIN, width=2)

        # Write Text
        y_cursor = MARGIN_TOP - 20 # Adjust so text sits on the line
        lines_on_this_page = 0
        
        while lines_on_this_page < max_lines_per_page and current_line_idx < len(lines):
            line_text = lines[current_line_idx]
            draw.text((MARGIN_LEFT + 5, y_cursor), line_text, font=font, fill=BLUE_INK)
            
            y_cursor += LINE_SPACING
            current_line_idx += 1
            lines_on_this_page += 1

        # Save to buffer
        bio = BytesIO()
        img.save(bio, 'PNG')
        bio.seek(0)
        pages.append(bio)

    return pages

# --- Bot Handlers ---

async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Greets the user."""
    await update.message.reply_text(
        "👋 Hi! I'm your AI Handwriting Tutor.\n\n"
        "Send me any doubt or question, and I'll explain it in a handwritten note style!\n"
        "Limit: 3 doubts per day."
    )

def check_rate_limit(user_id: int) -> bool:
    """Checks if user has exceeded their 3-doubt daily limit."""
    today = datetime.date.today().isoformat()
    if user_id not in user_usage or user_usage[user_id]["date"] != today:
        user_usage[user_id] = {"date": today, "count": 0}
    
    if user_usage[user_id]["count"] >= 3:
        return False
    
    user_usage[user_id]["count"] += 1
    return True

async def handle_message(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Processes doubts and generates images."""
    user_id = update.effective_user.id
    text = update.message.text

    if not text:
        return

    # 1. Rate Limiting
    if not check_rate_limit(user_id):
        await update.message.reply_text("❌ You've used your 3 free doubts for today. Come back tomorrow!")
        return

    status_msg = await update.message.reply_text("🤔 Thinking... (Gemini is analyzing your doubt)")

    try:
        # 2. AI Response Generation
        prompt = (
            f"You are a helpful school teacher. Explain the following doubt clearly, "
            f"step-by-step, using simple language. Avoid bold markdown symbols like ** or *. "
            f"Just use plain text and line breaks.\n\nQuery: {text}"
        )
        
        # Exponential backoff retry logic for API
        retries = 5
        response_text = ""
        for i in range(retries):
            try:
                response = model.generate_content(prompt)
                response_text = response.text
                break
            except Exception as e:
                if i == retries - 1: raise e
                await asyncio.sleep(2**i)

        await status_msg.edit_text("✍️ Writing your note...")

        # 3. Handwriting Generation
        pages = create_handwritten_pages(response_text)

        # 4. Send Images
        for page in pages:
            await update.message.reply_photo(photo=page)
        
        await status_msg.delete()

    except Exception as e:
        logger.error(f"Error handling doubt: {e}")
        await status_msg.edit_text("⚠️ Sorry, I encountered an error. Please try again later.")

# --- Flask & Webhook Setup ---

app = Flask(__name__)
application = None

@app.route("/webhook", methods=["POST"])
async def webhook():
    """Handle incoming Telegram updates via Webhook."""
    if application:
        await application.update_queue.put(
            Update.de_json(data=request.get_json(force=True), bot=application.bot)
        )
    return "OK", 200

@app.route("/health", methods=["GET"])
def health():
    return "Bot is running", 200

async def main():
    """Initializes the application."""
    global application
    
    # Create the PTB application
    application = Application.builder().token(TELEGRAM_TOKEN).build()

    # Add handlers
    application.add_handler(CommandHandler("start", start))
    application.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_message))

    # Determine mode: Webhook (Production) or Polling (Local Development)
    if WEBHOOK_URL:
        # This setup is for Render/Heroku where Flask runs in the same process
        await application.bot.set_webhook(url=f"{WEBHOOK_URL}/webhook")
        logger.info(f"Webhook set to {WEBHOOK_URL}/webhook")
    else:
        # Local testing
        logger.info("Starting bot in polling mode (Local)...")
        await application.initialize()
        await application.start()
        await application.updater.start_polling()
    
    return application

if __name__ == "__main__":
    # To run this integrated with Flask on Render:
    # Render will call 'gunicorn' or similar. 
    # For simplicity, we can use a small loop if running main.py directly
    if not WEBHOOK_URL:
        # Local Run
        loop = asyncio.get_event_loop()
        loop.run_until_complete(main())
        loop.run_forever()
    else:
        # Production Run (Webhook)
        # Note: In production, the bot runner usually needs to be started 
        # alongside the webserver.
        import threading
        
        def start_bot():
            loop = asyncio.new_event_loop()
            asyncio.set_event_loop(loop)
            loop.run_until_complete(main())
            loop.run_forever()

        threading.Thread(target=start_bot, daemon=True).start()
        app.run(host="0.0.0.0", port=PORT)

