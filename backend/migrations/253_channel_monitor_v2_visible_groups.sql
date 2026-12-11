ALTER TABLE channel_monitor_v2_config
    ADD COLUMN IF NOT EXISTS visible_group_ids BIGINT[];
