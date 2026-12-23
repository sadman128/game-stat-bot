from dotenv import load_dotenv
import os

load_dotenv()
VOICE_AGENT_SYSTEM_PROMPT = os.getenv("VOICE_AGENT_SYSTEM_PROMPT")
print(VOICE_AGENT_SYSTEM_PROMPT)