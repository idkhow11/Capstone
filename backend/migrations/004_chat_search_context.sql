ALTER TABLE public.chat_messages ADD COLUMN IF NOT EXISTS search_context json;
