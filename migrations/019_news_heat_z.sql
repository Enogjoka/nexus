-- NEXUS Task FIX2: news heat that means something.
--
-- state_vectors.news_heat held tanh(articles in 6 h / 10), which sat at ~1.0
-- permanently (TROUBLESHOOT_2026-11-13, F-10): 180 of 183 vectors >= 0.99 in
-- the week to 13 Nov. Its replacement is a z-score of the 6-hour article count
-- against the trailing 30 days of 6-hour counts, clipped to [-3, 3]
-- (sensors/news.py, news_heat_z). 0 = a normal 6 hours, +2 = unusually busy.
--
-- news_heat stays for history but is no longer written or read: it leaves
-- fusion/state_vector.py's column list, fusion/rag.py's dims and
-- fusion/regime.py's features. Rows before this migration have news_heat_z
-- NULL, which every reader treats as "absent", never as 0.

ALTER TABLE state_vectors ADD COLUMN IF NOT EXISTS news_heat_z NUMERIC(6,4);
