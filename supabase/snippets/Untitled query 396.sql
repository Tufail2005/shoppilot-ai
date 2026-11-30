SELECT
    m.conversation_id,
    m.id,
    m.role,
    m.content,
    m.memory_position,
    m.reply_to_message_id,
    m.created_at
FROM public.messages m
WHERE m.conversation_id = (
    SELECT id
    FROM public.conversations
    ORDER BY updated_at DESC
    LIMIT 1
)
ORDER BY
    COALESCE(m.memory_position, 0),
    m.created_at,
    m.id;