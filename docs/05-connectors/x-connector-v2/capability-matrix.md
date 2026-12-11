# R0 Capability Matrix — X Connector 2.0

- **Base `main` HEAD**: `9bf0036d8b773752c3c511004e8341acfdc53393`
- **Pinned Versions**: `twifork==2.5.0`, `twscrape==0.21.1`, `official_x_api` (existing v2)
- **Verification Basis**: Direct source-code inspection of upstream packages (not README claims).

| Capability (`XCapability`) | TwiFork (`2.5.0`) | twscrape (`0.21.1`) | Official X API (`v2`) | Notes / Product Policy |
|---|---|---|---|---|
| `session_verify` | SUPPORTED (`is_logged_in` / `user_id`) | SUPPORTED (in-memory cookie check + `verify_credentials` / `user_by_login`) | SUPPORTED (OAuth2 token check) | Mandatory before read/write |
| `search_posts` | SUPPORTED (`search_tweet`, `Result[Tweet]`) | SUPPORTED (`search`, async gen `Tweet`) | SUPPORTED (`GET /2/tweets/search/recent`) | UTC `[start, end)` post-filter; pagination cursor tracked |
| `get_post` | SUPPORTED (`get_tweet_by_id`) | SUPPORTED (`tweet_details`) | UNSUPPORTED (legacy v2 adapter only exposes `search_recent`) | Returns normalized `XPostObservation` with decimal string IDs |
| `get_user` | SUPPORTED (`get_user_by_screen_name`, `get_user_by_id`) | SUPPORTED (`user_by_login`, `user_by_id`) | UNSUPPORTED | Stable decimal `user_id` string always preserved |
| `search_users` | SUPPORTED (`search_user`, `Result[User]`) | SUPPORTED (`search_user`, async gen `User`) | UNSUPPORTED | Optional read capability |
| `get_user_timeline` | SUPPORTED (`get_user_tweets`) | SUPPORTED (`user_tweets`, `user_tweets_and_replies`) | UNSUPPORTED | Bounded by `max_posts` & `max_pages` |
| `get_replies` | SUPPORTED (`tweet.replies` / `get_thread`) | SUPPORTED (`tweet_replies` / `tweet_thread`) | UNSUPPORTED | `twscrape` may cap at ~10 on `ShowMoreThreads` (#215); marked partial when truncated |
| `get_quotes` | EMULATED (`search_tweet("quoted_tweet_id:<id>")`) | EMULATED (`search("quoted_tweet_id:<id>")`) | UNSUPPORTED | Neither upstream has native `Quotes` op; explicitly recorded in `coverage.source_query_kind` |
| `get_trends` | SUPPORTED (`get_trends(retry=False)`) | SUPPORTED (`trends`) | UNSUPPORTED | `retry=False` enforced on TwiFork |
| `get_home_timeline` | SUPPORTED (`get_timeline` / `get_latest_timeline`) | UNSUPPORTED | UNSUPPORTED | TwiFork only |
| `get_bookmarks` | SUPPORTED (`get_bookmarks`) | SUPPORTED (`bookmarks`) | UNSUPPORTED | Authenticated user's own bookmarks only |
| `get_lists` | SUPPORTED (`get_list_tweets`) | SUPPORTED (`list_timeline`) | UNSUPPORTED | Bounded pages |
| `get_communities` | SUPPORTED (`get_community_tweets`) | SUPPORTED (`community_tweets`) | UNSUPPORTED | Bounded pages |
| `get_notifications` | SUPPORTED (`get_notifications`) | UNSUPPORTED | UNSUPPORTED | TwiFork only; read-only |
| `filtered_stream` | **UNSUPPORTED (`UNSUPPORTED_TRANSPORT`)** | **UNSUPPORTED (`UNSUPPORTED_TRANSPORT`)** | **UNSUPPORTED** | Polling is NEVER disguised as real-time streaming |
| `write_create_post` | GATED (`create_tweet`, **default disabled**) | UNSUPPORTED | UNSUPPORTED | Requires Write Scope + Written Permission + Hash-bound Approval + Effect Ledger |
| `write_reply` | GATED (`create_tweet(reply_to=...)`, **default disabled**) | UNSUPPORTED | UNSUPPORTED | Same write safety gates |
| `write_quote` | GATED (`create_tweet(attachment_url=...)`, **default disabled**) | UNSUPPORTED | UNSUPPORTED | Same write safety gates |
| `write_like` | GATED (`favorite_tweet`, **default disabled**) | UNSUPPORTED | UNSUPPORTED | Same write safety gates |
| `write_repost` | GATED (`retweet`, **default disabled**) | UNSUPPORTED | UNSUPPORTED | Same write safety gates |
| `write_bookmark` | GATED (`bookmark_tweet`, **default disabled**) | UNSUPPORTED | UNSUPPORTED | Same write safety gates |
| `write_follow` | GATED (`follow_user` / `unfollow_user`, **default disabled**) | UNSUPPORTED | UNSUPPORTED | Same write safety gates; bulk auto-follow forbidden |
| `write_delete_post` | GATED (`delete_tweet`, **default disabled**) | UNSUPPORTED | UNSUPPORTED | Same write safety gates |
| `write_send_dm` | GATED (`send_dm`, **default disabled**) | UNSUPPORTED | UNSUPPORTED | Same write safety gates; indiscriminate bulk DM forbidden |
