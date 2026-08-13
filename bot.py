import os
import logging
from dotenv import load_dotenv
from groq import AsyncGroq
from telegram import Update, ForceReply
from telegram.constants import ChatAction
from telegram.ext import ApplicationBuilder, CommandHandler, MessageHandler, ContextTypes, filters

# Load environment variables from .env
load_dotenv()

# Get API keys
TELEGRAM_TOKEN = os.getenv("TELEGRAM_API_KEY")
GROQ_API_KEY = os.getenv("GROQ_API_KEY")

if not TELEGRAM_TOKEN:
    raise ValueError("Telegram API key not found in environment variables.")
if not GROQ_API_KEY:
    raise ValueError("Groq API key not found in environment variables.")

# Enable logging
logging.basicConfig(
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s", level=logging.INFO
)
logger = logging.getLogger(__name__)

async def start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Send a welcome message when the /start command is issued."""
    user = update.effective_user
    await update.message.reply_html(
        f"Hi {user.mention_html()}! 🚀 I am a super-fast bot powered by Groq AI. Send me any message and I'll get back to you instantly!",
        reply_markup=ForceReply(selective=True),
    )

async def handle_message(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Process user messages and get a response from Groq."""
    user_message = update.message.text
    groq_client: AsyncGroq = context.bot_data["groq_client"]

    await context.bot.send_chat_action(chat_id=update.effective_chat.id, action=ChatAction.TYPING)
    try:
        chat_completion = await groq_client.chat.completions.create(
            messages=[
                {"role": "system", "content": "You are a helpful, cool, and friendly AI assistant. Keep your responses engaging and concise."},
                {"role": "user", "content": user_message},
            ],
            model="llama-3.3-70b-versatile",
        )
        reply_text = chat_completion.choices[0].message.content.strip()
    except Exception as e:
        logger.error("Groq request failed: %s", e)
        reply_text = "Oops! My brain hit a snag. Please try again in a moment. 😵"
    
    # Handle Telegram's 4096 character limit
    for i in range(0, len(reply_text), 4000):
        await update.message.reply_text(reply_text[i:i + 4000])

def main() -> None:
    """Start the Telegram bot."""
    application = ApplicationBuilder().token(TELEGRAM_TOKEN).build()
    
    # Initialize AsyncGroq client safely inside bot_data to bind it to the active event loop
    application.bot_data["groq_client"] = AsyncGroq(api_key=GROQ_API_KEY)

    application.add_handler(CommandHandler("start", start))
    application.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_message))

    logger.info("Bot is starting with Groq brain (polling mode)...")
    application.run_polling()

if __name__ == "__main__":
    main()
