-- Birden fazla LLM sağlayıcısı: her sağlayıcının günlük bütçesi ayrı sayılır.
ALTER TABLE llm_usage ADD COLUMN provider TEXT NOT NULL DEFAULT 'gemini';
