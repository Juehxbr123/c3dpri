ALTER TABLE orders
  ADD COLUMN IF NOT EXISTS telegram_delivery_status VARCHAR(32) NOT NULL DEFAULT 'pending' AFTER order_payload,
  ADD COLUMN IF NOT EXISTS telegram_text_sent TINYINT(1) NOT NULL DEFAULT 0 AFTER telegram_delivery_status,
  ADD COLUMN IF NOT EXISTS telegram_files_total INT NOT NULL DEFAULT 0 AFTER telegram_text_sent,
  ADD COLUMN IF NOT EXISTS telegram_files_sent INT NOT NULL DEFAULT 0 AFTER telegram_files_total,
  ADD COLUMN IF NOT EXISTS telegram_delivery_attempts INT NOT NULL DEFAULT 0 AFTER telegram_files_sent,
  ADD COLUMN IF NOT EXISTS telegram_last_attempt_at DATETIME NULL AFTER telegram_delivery_attempts,
  ADD COLUMN IF NOT EXISTS telegram_next_attempt_at DATETIME NULL AFTER telegram_last_attempt_at,
  ADD COLUMN IF NOT EXISTS telegram_last_error TEXT NULL AFTER telegram_next_attempt_at,
  ADD COLUMN IF NOT EXISTS telegram_delivered_at DATETIME NULL AFTER telegram_last_error,
  ADD COLUMN IF NOT EXISTS telegram_chat_id_used VARCHAR(255) NULL AFTER telegram_delivered_at,
  ADD COLUMN IF NOT EXISTS telegram_summary_message_id BIGINT NULL AFTER telegram_chat_id_used,
  ADD KEY IF NOT EXISTS idx_orders_tg_delivery (telegram_delivery_status, telegram_next_attempt_at);

ALTER TABLE order_files ADD COLUMN IF NOT EXISTS file_name VARCHAR(255) NULL;
ALTER TABLE order_files ADD COLUMN IF NOT EXISTS file_type VARCHAR(255) NULL;
UPDATE order_files
SET file_name = COALESCE(file_name, original_name),
    file_type = COALESCE(file_type, mime_type)
WHERE file_name IS NULL OR file_type IS NULL;

CREATE TABLE IF NOT EXISTS order_file_delivery (
  id BIGINT UNSIGNED NOT NULL AUTO_INCREMENT,
  order_id BIGINT UNSIGNED NOT NULL,
  order_file_id BIGINT UNSIGNED NOT NULL,
  telegram_sent TINYINT(1) NOT NULL DEFAULT 0,
  telegram_message_id BIGINT NULL,
  delivery_attempts INT NOT NULL DEFAULT 0,
  last_attempt_at DATETIME NULL,
  next_attempt_at DATETIME NULL,
  last_error TEXT NULL,
  delivered_at DATETIME NULL,
  created_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
  updated_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
  PRIMARY KEY (id),
  UNIQUE KEY uniq_order_file_delivery_file (order_file_id),
  KEY idx_order_file_delivery_order (order_id, telegram_sent, next_attempt_at),
  CONSTRAINT fk_order_file_delivery_order FOREIGN KEY (order_id) REFERENCES orders(id) ON DELETE CASCADE,
  CONSTRAINT fk_order_file_delivery_file FOREIGN KEY (order_file_id) REFERENCES order_files(id) ON DELETE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

INSERT INTO order_file_delivery (order_id, order_file_id, telegram_sent, next_attempt_at)
SELECT ofi.order_id, ofi.id, 0, NOW()
FROM order_files ofi
LEFT JOIN order_file_delivery ofd ON ofd.order_file_id = ofi.id
WHERE ofd.id IS NULL;
