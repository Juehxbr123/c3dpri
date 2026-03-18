SET @orders_status_col := (
  SELECT IF(
    EXISTS(
      SELECT 1 FROM information_schema.columns
      WHERE table_schema = DATABASE() AND table_name = 'orders' AND column_name = 'telegram_delivery_status'
    ),
    'SELECT 1',
    "ALTER TABLE orders ADD COLUMN telegram_delivery_status VARCHAR(32) NOT NULL DEFAULT 'pending' AFTER order_payload"
  )
);
PREPARE stmt FROM @orders_status_col;
EXECUTE stmt;
DEALLOCATE PREPARE stmt;

SET @orders_text_sent_col := (
  SELECT IF(
    EXISTS(
      SELECT 1 FROM information_schema.columns
      WHERE table_schema = DATABASE() AND table_name = 'orders' AND column_name = 'telegram_text_sent'
    ),
    'SELECT 1',
    "ALTER TABLE orders ADD COLUMN telegram_text_sent TINYINT(1) NOT NULL DEFAULT 0 AFTER telegram_delivery_status"
  )
);
PREPARE stmt FROM @orders_text_sent_col;
EXECUTE stmt;
DEALLOCATE PREPARE stmt;

SET @orders_files_total_col := (
  SELECT IF(
    EXISTS(
      SELECT 1 FROM information_schema.columns
      WHERE table_schema = DATABASE() AND table_name = 'orders' AND column_name = 'telegram_files_total'
    ),
    'SELECT 1',
    "ALTER TABLE orders ADD COLUMN telegram_files_total INT NOT NULL DEFAULT 0 AFTER telegram_text_sent"
  )
);
PREPARE stmt FROM @orders_files_total_col;
EXECUTE stmt;
DEALLOCATE PREPARE stmt;

SET @orders_files_sent_col := (
  SELECT IF(
    EXISTS(
      SELECT 1 FROM information_schema.columns
      WHERE table_schema = DATABASE() AND table_name = 'orders' AND column_name = 'telegram_files_sent'
    ),
    'SELECT 1',
    "ALTER TABLE orders ADD COLUMN telegram_files_sent INT NOT NULL DEFAULT 0 AFTER telegram_files_total"
  )
);
PREPARE stmt FROM @orders_files_sent_col;
EXECUTE stmt;
DEALLOCATE PREPARE stmt;

SET @orders_attempts_col := (
  SELECT IF(
    EXISTS(
      SELECT 1 FROM information_schema.columns
      WHERE table_schema = DATABASE() AND table_name = 'orders' AND column_name = 'telegram_delivery_attempts'
    ),
    'SELECT 1',
    "ALTER TABLE orders ADD COLUMN telegram_delivery_attempts INT NOT NULL DEFAULT 0 AFTER telegram_files_sent"
  )
);
PREPARE stmt FROM @orders_attempts_col;
EXECUTE stmt;
DEALLOCATE PREPARE stmt;

SET @orders_last_attempt_col := (
  SELECT IF(
    EXISTS(
      SELECT 1 FROM information_schema.columns
      WHERE table_schema = DATABASE() AND table_name = 'orders' AND column_name = 'telegram_last_attempt_at'
    ),
    'SELECT 1',
    "ALTER TABLE orders ADD COLUMN telegram_last_attempt_at DATETIME NULL AFTER telegram_delivery_attempts"
  )
);
PREPARE stmt FROM @orders_last_attempt_col;
EXECUTE stmt;
DEALLOCATE PREPARE stmt;

SET @orders_next_attempt_col := (
  SELECT IF(
    EXISTS(
      SELECT 1 FROM information_schema.columns
      WHERE table_schema = DATABASE() AND table_name = 'orders' AND column_name = 'telegram_next_attempt_at'
    ),
    'SELECT 1',
    "ALTER TABLE orders ADD COLUMN telegram_next_attempt_at DATETIME NULL AFTER telegram_last_attempt_at"
  )
);
PREPARE stmt FROM @orders_next_attempt_col;
EXECUTE stmt;
DEALLOCATE PREPARE stmt;

SET @orders_last_error_col := (
  SELECT IF(
    EXISTS(
      SELECT 1 FROM information_schema.columns
      WHERE table_schema = DATABASE() AND table_name = 'orders' AND column_name = 'telegram_last_error'
    ),
    'SELECT 1',
    "ALTER TABLE orders ADD COLUMN telegram_last_error TEXT NULL AFTER telegram_next_attempt_at"
  )
);
PREPARE stmt FROM @orders_last_error_col;
EXECUTE stmt;
DEALLOCATE PREPARE stmt;

SET @orders_delivered_at_col := (
  SELECT IF(
    EXISTS(
      SELECT 1 FROM information_schema.columns
      WHERE table_schema = DATABASE() AND table_name = 'orders' AND column_name = 'telegram_delivered_at'
    ),
    'SELECT 1',
    "ALTER TABLE orders ADD COLUMN telegram_delivered_at DATETIME NULL AFTER telegram_last_error"
  )
);
PREPARE stmt FROM @orders_delivered_at_col;
EXECUTE stmt;
DEALLOCATE PREPARE stmt;

SET @orders_chat_id_used_col := (
  SELECT IF(
    EXISTS(
      SELECT 1 FROM information_schema.columns
      WHERE table_schema = DATABASE() AND table_name = 'orders' AND column_name = 'telegram_chat_id_used'
    ),
    'SELECT 1',
    "ALTER TABLE orders ADD COLUMN telegram_chat_id_used VARCHAR(255) NULL AFTER telegram_delivered_at"
  )
);
PREPARE stmt FROM @orders_chat_id_used_col;
EXECUTE stmt;
DEALLOCATE PREPARE stmt;

SET @orders_summary_message_id_col := (
  SELECT IF(
    EXISTS(
      SELECT 1 FROM information_schema.columns
      WHERE table_schema = DATABASE() AND table_name = 'orders' AND column_name = 'telegram_summary_message_id'
    ),
    'SELECT 1',
    "ALTER TABLE orders ADD COLUMN telegram_summary_message_id BIGINT NULL AFTER telegram_chat_id_used"
  )
);
PREPARE stmt FROM @orders_summary_message_id_col;
EXECUTE stmt;
DEALLOCATE PREPARE stmt;

SET @orders_delivery_idx := (
  SELECT IF(
    EXISTS(
      SELECT 1 FROM information_schema.statistics
      WHERE table_schema = DATABASE() AND table_name = 'orders' AND index_name = 'idx_orders_tg_delivery'
    ),
    'SELECT 1',
    'ALTER TABLE orders ADD KEY idx_orders_tg_delivery (telegram_delivery_status, telegram_next_attempt_at)'
  )
);
PREPARE stmt FROM @orders_delivery_idx;
EXECUTE stmt;
DEALLOCATE PREPARE stmt;

SET @order_files_name_col := (
  SELECT IF(
    EXISTS(
      SELECT 1 FROM information_schema.columns
      WHERE table_schema = DATABASE() AND table_name = 'order_files' AND column_name = 'file_name'
    ),
    'SELECT 1',
    'ALTER TABLE order_files ADD COLUMN file_name VARCHAR(255) NULL'
  )
);
PREPARE stmt FROM @order_files_name_col;
EXECUTE stmt;
DEALLOCATE PREPARE stmt;

SET @order_files_type_col := (
  SELECT IF(
    EXISTS(
      SELECT 1 FROM information_schema.columns
      WHERE table_schema = DATABASE() AND table_name = 'order_files' AND column_name = 'file_type'
    ),
    'SELECT 1',
    'ALTER TABLE order_files ADD COLUMN file_type VARCHAR(255) NULL'
  )
);
PREPARE stmt FROM @order_files_type_col;
EXECUTE stmt;
DEALLOCATE PREPARE stmt;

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
