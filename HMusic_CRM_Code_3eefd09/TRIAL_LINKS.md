# Trial scheduling

Open an intake as manager, choose **Find trial times**, then select a private course matching the intake duration. Search saved working windows or supply verified hours for one date. A separate weekly extension request requires a scheduled lesson ending in that room at the end of the teacher's allocated hours. Only an affirmative reply makes an extension selectable for the family.

Review destinations and choices before authorizing delivery. Teachers receive an individual SMS. Families receive SMS or, when the phone is blank, email at the intake address. No family account is required. Opening the invitation never selects a time. The manager must confirm the choice to create a lesson, then separately approve confirmations and releases. No tentative booking is created. Slots can disappear before approval.

The request is stored in trial_link_requests. A version check and Studio write lock serialize submissions. The provider call follows a committed claim. Accepted means provider acceptance only. For Unknown or Check provider, reconcile with the provider before taking action. Do not blindly resend. To cancel an unbooked round and revoke links, close the round. The 48-hour private links use a fragment and require JavaScript and session cookies. Only token digests are persisted.

The existing intake notification remains in place. Replies create inbox notifications directly. With HMUSIC_STUDIO_AUTOMATION=1 the Studio worker checks for overdue requests after 24 hours without a response. HMUSIC_TRIAL_TRAVEL_MIN defaults to 30 between campuses. Confirm the HTTPS origin in HMUSIC_PUBLIC_URL, sender configuration and campus addresses before use. HMUSIC_TRIAL_SMS=0 and HMUSIC_TRIAL_EMAIL=0 disable the respective manual sends. There is no automatic delivery to teachers or families.

Orca webhook delivery is off by default. Enable only with HMUSIC_TRIAL_WEBHOOK=1, HMUSIC_TRIAL_WEBHOOK_URL (HTTPS) and HMUSIC_TRIAL_WEBHOOK_SECRET. The endpoint receives a bearer credential, an Idempotency-Key and JSON containing event, request_id and id. No name, contact information, choice, free text or invitation URL is sent. Reconcile unknown deliveries in trial_link_events. Disabled events do not replay.

Rollback by setting HMUSIC_TRIAL_LINKS=0 or reverting the release. Leave the two additive tables intact. Existing schedules and inbox messages survive rollback. Reconcile any already sent invitations separately. Run python -m unittest test_trial_links test_trial_enrollment test_owner_workspace before release.

Bearer authentication remains the default. For a verified Orca HTTPS URL only, set HMUSIC_TRIAL_WEBHOOK_AUTH to orca_url: followed by the lowercase SHA-256 hex digest of the exact URL, computed inside the service. Verify the destination independently before pinning. A changed URL requires a new pin. A mismatched pin or unrecognized mode blocks dispatch. Redirects and automatic fallback are disabled for all modes.
