#!.env/bin/python

import argparse
import datetime
import sys
import time
import webbrowser
from collections import namedtuple

import config
import plaidapi
import transactionsdb
from plaidapi import HostedLink, LinkSessionOutcome, PlaidAccountUpdateNeeded, PlaidError


def parse_options():
    parser = argparse.ArgumentParser(
        description="Synchronize Plaid transactions and balances to local SQLite3 database"
    )

    def valid_date(value):
        try:
            return datetime.datetime.strptime(value, "%Y-%m-%d").date()
        except ValueError as e:
            print(f"Parsing failed with error: {e}")
            parser.error("Cannot parse [%s] as valid YYYY-MM-DD date" % value)

    parser.add_argument(
        "-v",
        "--verbose",
        dest="verbose",
        action="store_true",
        help="If set, status messages will be output during sync process.",
    )
    parser.add_argument(
        "-c",
        "--config",
        dest="config_file",
        required=True,
        help="[REQUIRED] Configuration filename",
        metavar="CONFIG_FILE",
    )
    parser.add_argument(
        "-b",
        "--balances",
        dest="balances",
        action="store_true",
        help="If true, updated balance information (slow) is loaded. Defaults to false.",
    )
    parser.add_argument(
        "-s",
        "--start_date",
        dest="start_date",
        type=valid_date,
        help="[YYYY-MM-DD] Start date for querying transactions. If ommitted, 30 days ago is used.",
    )
    parser.add_argument(
        "-e",
        "--end_date",
        dest="end_date",
        type=valid_date,
        help="[YYYY-MM-DD] End date for querying transactions. If ommitted, tomorrow is used.",
    )
    parser.add_argument(
        "--date-range-sync",
        dest="date_range_sync",
        action="store_true",
        help="Use the project's original date-range based manual sync.",
    )
    parser.add_argument(
        "--update-account",
        dest="update_account",
        help="Specify the name of the account to run the update process for."
        "To be used when Plaid returns an error that credetials are out of date for an account.",
    )
    parser.add_argument(
        "--link-account",
        dest="link_account",
        help="Run with this option to set up an entirely new account through Plaid.",
    )
    args = parser.parse_args()

    if args.date_range_sync:
        if not args.start_date:
            args.start_date = (
                datetime.datetime.now() - datetime.timedelta(days=30)
            ).date()

        if not args.end_date:
            args.end_date = datetime.datetime.now().date()

        if args.end_date < args.start_date:
            parser.error(
                "End date [%s] cannot be before start date [%s]"
                % (args.end_date, args.start_date)
            )
            sys.exit(1)

    return args


class SyncCounts(
    namedtuple(
        "SyncCounts",
        [
            "new",
            "new_pending",
            "archived",
            "archived_pending",
            "total_fetched",
            "accounts",
        ],
    )
):
    pass


class PlaidSynchronizer:
    def __init__(
        self,
        db: transactionsdb.TransactionsDB,
        plaid: plaidapi.PlaidAPI,
        account_name: str,
        access_token: str,
        included_accounts=None,
    ):
        self.transactions = {}
        self.db = db
        self.plaid = plaid
        self.account_name = account_name
        self.access_token = access_token
        self.plaid_error = None
        self.item_info = None
        self.counts = SyncCounts(0, 0, 0, 0, 0, 0)
        self.investment_counts = None
        self.investment_error = None
        # Masks and/or account_ids from config; empty stores every account.
        self.included_accounts = list(included_accounts or [])
        # Resolved account_ids, or None for "no filter". Set once balances arrive.
        self.allowed_account_ids = None

    def resolve_included_accounts(self, balances, verbose=False):
        """Turn the configured masks/account_ids into a set of account_ids.

        Masks are what a statement shows and what a human will actually type, but
        only the balances response carries them, so resolution happens here rather
        than in config. A configured account that matches nothing is called out:
        silently syncing everything would defeat the point of the setting.
        """
        if not self.included_accounts:
            return

        wanted = set(self.included_accounts)
        allowed, matched = set(), set()
        for balance in balances or []:
            for key in (balance.account_id, balance.account_number):
                if key and str(key) in wanted:
                    allowed.add(balance.account_id)
                    matched.add(str(key))

        # An account_id can be honoured without balances; a mask cannot.
        for entry in wanted - matched:
            if len(entry) > 12:
                allowed.add(entry)
                matched.add(entry)

        for entry in sorted(wanted - matched):
            print(
                "    WARNING: configured account [%s] matched nothing on %s"
                % (entry, self.account_name),
                file=sys.stderr,
            )

        self.allowed_account_ids = allowed
        if verbose:
            print(
                "    Storing %d of %d accounts (filtered by config)"
                % (len(allowed), len(balances or []))
            )

    def keep(self, records):
        """Drop anything belonging to an account the config excludes."""
        if self.allowed_account_ids is None:
            return records
        return [r for r in records if r.account_id in self.allowed_account_ids]

    def add_transactions(self, transactions):
        self.transactions.update(
            dict(map(lambda t: (t.transaction_id, t), transactions))
        )

    def count_pending(self, tids):
        return len(
            [
                tid
                for tid in tids
                if self.transactions.get(tid) and self.transactions[tid].pending
            ]
        )

    def sync_with_cursor(self, days_requested, fetch_balances=True, verbose=False):
        """
        Sync transactions using Plaid's /transactions/sync endpoint with cursor-based pagination.
        This is more efficient than date-range syncing as it only fetches updates.
        """
        try:
            if verbose:
                print("Account: %s (using cursor-based sync)" % self.account_name)
                print("    Fetching item (bank login) info")
            self.item_info = self.plaid.get_item_info(self.access_token)

            balances = None
            if fetch_balances or self.included_accounts:
                # Balances also resolve configured masks to account_ids, so fetch
                # them either way; they are only stored if the caller asked.
                if verbose:
                    print("     Fetching current balances")
                balances = self.plaid.get_account_balance(self.access_token)

            self.resolve_included_accounts(balances, verbose=verbose)
            balances = self.keep(balances) if fetch_balances else None

            last_cursor = self.db.get_last_sync_cursor(self.item_info.item_id)

            if verbose:
                cursor_msg = (
                    f"from cursor {last_cursor[:20]}..."
                    if last_cursor
                    else "initial sync"
                )
                print(f"    Syncing transactions {cursor_msg}")

            sync_result = self.plaid.sync_transactions(
                access_token=self.access_token,
                cursor=last_cursor,
                status_callback=(
                    lambda added, modified, removed, has_next: print(
                        f"        {added} added, {modified} modified, {removed} removed (more: {has_next})"
                    )
                )
                if verbose
                else None,
            )

            # Process added transactions
            # Filter here rather than at save time, so the reported counts
            # describe what was actually stored.
            added_transactions = self.keep(sync_result["added"])
            modified_transactions = self.keep(sync_result["modified"])
            removed_transaction_ids = sync_result["removed"]

            self.add_transactions(added_transactions)
            self.add_transactions(modified_transactions)

            account_ids = set()
            if added_transactions or modified_transactions:
                account_ids = set(
                    t.account_id for t in added_transactions + modified_transactions
                )

            self.counts = SyncCounts(
                new=len(added_transactions),
                new_pending=self.count_pending(
                    [t.transaction_id for t in added_transactions]
                ),
                archived=len(removed_transaction_ids),
                archived_pending=0,  # Removed transactions don't have pending info
                total_fetched=len(added_transactions) + len(modified_transactions),
                accounts=len(account_ids),
            )

            if verbose:
                print(
                    "    Synced %d added (%d pending), %d modified, %d removed transactions from %d accounts"
                    % (
                        self.counts.new,
                        self.counts.new_pending,
                        len(modified_transactions),
                        len(removed_transaction_ids),
                        self.counts.accounts,
                    )
                )

            # Archive/remove transactions that were removed
            # if removed_transaction_ids:
            #     if verbose:
            #         print("    Removing %d transactions" % len(removed_transaction_ids))
            #     self.db.archive_transactions(removed_transaction_ids)

            if verbose:
                print(
                    "    Saving %d balances, %d new transactions, %d modified transactions"
                    % (
                        len(balances) if balances else 0,
                        len(added_transactions),
                        len(modified_transactions),
                    )
                )

            # Save data to database
            self.db.save_item_info(self.item_info)

            if balances:
                for balance in balances:
                    self.db.save_balance(self.item_info.item_id, balance)

            # Save new and modified transactions
            for transaction in added_transactions:
                self.db.save_transaction(transaction)

            for transaction in modified_transactions:
                self.db.save_transaction(
                    transaction
                )  # This should update existing records

            # Save the cursor for next sync
            self.db.save_sync_cursor(self.item_info.item_id, sync_result["cursor"])

            self.sync_investments(days_requested=days_requested, verbose=verbose)

        except plaidapi.PlaidError as ex:
            self.plaid_error = ex

    def sync_investments(self, days_requested: int, verbose=False):
        """
        Pull brokerage/IRA activity and positions, if this item consented to the
        investments product.

        Investments are a separate Plaid product from transactions with their own
        consent, so most items skip this entirely. Failures here are recorded but
        never raised: an item's cash transactions have already been stored by the
        time this runs, and losing those to a brokerage-side error would be a bad
        trade. Grant consent with:

            [Account Name]
            additional_consented_products = investments

        then re-run --update-account for that account.
        """
        if "investments" not in self.item_info.consented_products:
            if verbose:
                print("    Investments not consented for this item — skipping")
            return

        end_date = datetime.datetime.now().date()
        start_date = end_date - datetime.timedelta(days=days_requested)

        try:
            if verbose:
                print(f"    Fetching investment transactions since {start_date}")
            result = self.plaid.get_investment_transactions(
                access_token=self.access_token,
                start_date=start_date,
                end_date=end_date,
                status_callback=(lambda c, t: print("        %d/%d fetched" % (c, t)))
                if verbose
                else None,
            )

            investment_transactions = self.keep(result["transactions"])

            # Securities first: transactions reference them by id, and storing
            # them in this order means the DB is never briefly inconsistent.
            # Securities are item-wide reference data, not per-account, so they
            # are stored unfiltered.
            for security in result["securities"]:
                self.db.save_security(security)
            for transaction in investment_transactions:
                self.db.save_investment_transaction(transaction)

            if verbose:
                print("     Fetching investment holdings")
            holdings = self.plaid.get_investment_holdings(self.access_token)
            kept_holdings = self.keep(holdings["holdings"])
            for security in holdings["securities"]:
                self.db.save_security(security)
            for holding in kept_holdings:
                self.db.save_holding(holding)

            self.investment_counts = (
                len(investment_transactions),
                len(kept_holdings),
            )

            if verbose:
                print(
                    "    Saved %d investment transactions, %d holdings"
                    % self.investment_counts
                )

        except plaidapi.PlaidError as ex:
            self.investment_error = ex
            if verbose:
                print("    Investments unavailable: %s" % ex)

    def sync(
        self,
        start_date,
        end_date,
        days_requested,
        fetch_balances=True,
        verbose=False,
        use_cursor_sync=True,
    ):
        # New default sync method using plaid's /transactions/sync endpoint
        if use_cursor_sync:
            return self.sync_with_cursor(
                days_requested=days_requested,
                fetch_balances=fetch_balances,
                verbose=verbose,
            )

        # Original date-range based sync method
        try:
            if verbose:
                print("Account: %s" % self.account_name)
                print("    Fetching item (bank login) info")
            self.item_info = self.plaid.get_item_info(self.access_token)

            balances = None
            if fetch_balances or self.included_accounts:
                if verbose:
                    print("     Fetching current balances")
                balances = self.plaid.get_account_balance(self.access_token)

            self.resolve_included_accounts(balances, verbose=verbose)
            balances = self.keep(balances) if fetch_balances else None

            if verbose:
                print(
                    "    Fetching transactions from %s to %s" % (start_date, end_date)
                )

            self.add_transactions(
                self.keep(self.plaid.get_transactions(
                    access_token=self.access_token,
                    start_date=start_date,
                    end_date=end_date,
                    status_callback=(
                        lambda c, t: print("        %d/%d fetched" % (c, t))
                    )
                    if verbose
                    else None,
                ))
            )

            account_ids = set(t.account_id for t in self.transactions.values())
            tids_existing = set(
                self.db.get_transaction_ids(start_date, end_date, list(account_ids))
            )
            tids_fetched = set(self.transactions.keys())
            tids_new = tids_fetched.difference(tids_existing)
            tids_to_archive = tids_existing.difference(tids_fetched)

            self.add_transactions(self.db.fetch_transactions_by_id(tids_to_archive))

            self.counts = SyncCounts(
                new=len(tids_new),
                new_pending=self.count_pending(tids_new),
                archived=len(tids_to_archive),
                archived_pending=self.count_pending(tids_to_archive),
                total_fetched=len(tids_fetched),
                accounts=len(account_ids),
            )

            if verbose:
                print(
                    "    Fetched %d new (%d pending), %d to archive (%d were pending), %d total transactions from %d accounts"
                    % (
                        self.counts.new,
                        self.counts.new_pending,
                        self.counts.archived,
                        self.counts.archived_pending,
                        self.counts.total_fetched,
                        self.counts.accounts,
                    )
                )

            # if verbose:
            #     print("    Archiving %d transactions" % (len(tids_to_archive)))

            # if len(tids_to_archive) > 0:
            #     self.db.archive_transactions(list(tids_to_archive))

            if verbose:
                print(
                    "    Saving %d balances, %d transactions"
                    % (len(balances), len(tids_new))
                )

            self.db.save_item_info(self.item_info)

            if balances:
                for balance in balances:
                    self.db.save_balance(self.item_info.item_id, balance)

            for tid in tids_new:
                self.db.save_transaction(self.transactions[tid])

        except plaidapi.PlaidError as ex:
            self.plaid_error = ex


def try_get_tqdm():
    try:
        import tqdm

        return tqdm.tqdm
    except:  # NOQA E722
        return None


def wait_for_hosted_link(
    plaid: plaidapi.PlaidAPI,
    hosted_link: HostedLink,
    poll_interval: float = 2.0,
) -> LinkSessionOutcome:
    """Open the Hosted Link URL and poll Plaid until the session finishes."""
    print("Open the following page in your browser to continue:")
    print(f"    {hosted_link.url}")
    webbrowser.open(hosted_link.url)
    print("Waiting for Plaid Link to complete in your browser (Ctrl+C to cancel)...")

    started_logged = False
    try:
        while True:
            outcome = plaid.get_link_session_outcome(hosted_link.link_token)
            if outcome.started and not started_logged:
                print("Browser session started...")
                started_logged = True
            if outcome.finished:
                if outcome.institution_name:
                    print(f"Institution: {outcome.institution_name}")
                if outcome.accounts:
                    print(f"Accounts: {', '.join(outcome.accounts)}")
                return outcome
            time.sleep(poll_interval)
    except KeyboardInterrupt:
        print("\nKeyboard interrupt received, exiting.")
        sys.exit(0)


def update_account(cfg: config.Config, plaid: plaidapi.PlaidAPI, account_name: str):
    try:
        print("Starting account update process for [%s]" % account_name)

        if account_name not in cfg.get_enabled_accounts():
            print("Unknown account name [%s]." % account_name, file=sys.stderr)
            print("Configured accounts: ", file=sys.stderr)
            for account in cfg.get_enabled_accounts():
                print("    %s" % account, file=sys.stderr)
            sys.exit(1)

        if cfg.environment == "sandbox":
            print("\nSandbox mode. Resetting credentials prior to update.\n")
            try:
                plaid.sandbox_reset_login(cfg.get_account_access_token(account_name))
            except PlaidAccountUpdateNeeded:
                # the point is to get it into this state
                # so just ignore and proceed
                pass

        extra_products = cfg.get_additional_consented_products(account_name)
        if extra_products:
            print("Also requesting consent for: %s" % ", ".join(extra_products))

        hosted_link = plaid.get_link_token(
            access_token=cfg.get_account_access_token(account_name),
            days_requested=cfg.get_days_requested(),
            additional_consented_products=extra_products,
        )

        print(
            "This will prompt you for updated credentials or account selections in your browser. "
            "You can safely close the browser window once the process completes.\n"
        )

        outcome = wait_for_hosted_link(plaid, hosted_link)

        if outcome.error_message:
            print(f"\nUpdate did not complete: {outcome.error_message}")
            if outcome.link_session_id:
                print(f"Link session ID: {outcome.link_session_id}")
            print("This is OK. You can try syncing to confirm, or")
            print("retry the update process. The account data/link")
            print("is not lost.")
            sys.exit(1)

        if outcome.public_token:
            print(f"\nPublic token obtained [{outcome.public_token}].\n")
        else:
            print("\nAccount update completed.\n")

        print(
            "There is nothing else to do, the account should sync "
            "properly now with the existing credentials."
        )

        sys.exit(0)
    except PlaidError as ex:
        print("")
        print("Unhandled exception during account update process.")
        print(ex)


def link_account(cfg: config.Config, plaid: plaidapi.PlaidAPI, account_name: str):
    if account_name in cfg.get_all_config_sections():
        print("Cannot link new account - the account name you selected")
        print("is already defined in your local configuration. Re-run with")
        print("a different name.")
        sys.exit(1)

    # need the special token to initiate a link attempt
    # A new account has no config section yet, so only the [plaid-sync] default
    # applies here; per-account extras take effect on a later --update-account.
    hosted_link = plaid.get_link_token(
        days_requested=cfg.get_days_requested(),
        additional_consented_products=cfg.get_additional_consented_products(account_name),
    )

    print(f"Linking new account [{account_name}] through Plaid Hosted Link.")
    print(
        "Make sure you save the public token returned until the account is fully linked. "
        "The token cannot be recovered if lost, and will count against any limits your account may have."
    )
    print()

    outcome = wait_for_hosted_link(plaid, hosted_link)

    if outcome.error_message or not outcome.public_token:
        print("**** WARNING ****")
        if outcome.error_message:
            print(f"Plaid Link exited: {outcome.error_message}")
        else:
            print(
                "Plaid Link process did not return a public token to exchange for a permanent token."
            )
        if outcome.link_session_id:
            print(f"Link session ID: {outcome.link_session_id}")
        sys.exit(1)

    public_token = outcome.public_token
    print("")
    print(f"Public token obtained [{public_token}]. Exchanging for access token.")
    print("The above credentials cannot be retrieved again, if not exchanged/saved.")

    try:
        exchange_response = plaid.exchange_public_token(public_token)
    except PlaidError as ex:
        print("**** WARNING ****")
        print("Error exchanging Plaid public token for access token.")
        print("")
        print(f"Public token: {public_token}")
        print("The above credentials cannot be retrieved again, if not exchanged/saved.")
        print("")
        print(ex)
        sys.exit(1)

    access_token = exchange_response

    print("Access token received: %s" % access_token)
    print("")

    print("Saving new link to configuration file")
    try:
        cfg.add_account(account_name, access_token)
    except Exception as ex:
        print("**** WARNING ****")
        print(f"Failed to save access token to configuration file: {ex}\n")
        print("Add the following section to your configuration file manually so the link is not lost:")
        print(f"\n[{account_name}]\naccess_token = {access_token}\n")
        sys.exit(1)

    print("")
    print(f"{account_name} is linked and is ready to sync.")

    sys.exit(0)


def main():
    args = parse_options()
    cfg = config.Config(args.config_file)
    db = transactionsdb.TransactionsDB(cfg.get_dbfile())
    plaid = plaidapi.PlaidAPI(**cfg.get_plaid_client_config())

    if args.update_account:
        update_account(cfg, plaid, args.update_account)
        return

    if args.link_account:
        link_account(cfg, plaid, args.link_account)
        return

    if not cfg.get_enabled_accounts():
        print(
            "There are no configured Plaid accounts in the specified "
            "configuration file."
        )
        print("")
        print("Re-run with --link-account to add one.")
        sys.exit(1)

    results = {}

    def process_account(account_name):
        sync = PlaidSynchronizer(
            db,
            plaid,
            account_name,
            cfg.get_account_access_token(account_name),
            included_accounts=cfg.get_included_accounts(account_name),
        )
        if args.date_range_sync:
            sync.sync(
                args.start_date,
                args.end_date,
                days_requested=cfg.get_days_requested(),
                fetch_balances=args.balances,
                verbose=args.verbose,
                use_cursor_sync=False,
            )
        else:
            sync.sync(
                start_date=None,  # Not used in cursor sync
                end_date=None,  # Not used in cursor sync
                days_requested=cfg.get_days_requested(),
                fetch_balances=args.balances,
                verbose=args.verbose,
                use_cursor_sync=True,
            )
        results[account_name] = sync

    tqdm = try_get_tqdm() if not args.verbose else None
    if tqdm:
        sync_type = "date-range" if args.date_range_sync else "cursor-based"
        for account_name in tqdm(
            cfg.get_enabled_accounts(),
            desc=f"Synchronizing Plaid accounts ({sync_type})",
            leave=False,
        ):
            process_account(account_name)
    else:
        for account_name in cfg.get_enabled_accounts():
            process_account(account_name)

    print("")
    print("")
    sync_type = "date-range" if args.date_range_sync else "cursor-based"
    print(
        "Finished syncing %d Plaid accounts using %s sync" % (len(results), sync_type)
    )
    print("")
    for account_name, sync in results.items():
        print(
            "%-50s: %2d new transactions (%d pending), %2d archived transactions over %d accounts"
            % (
                account_name,
                sync.counts.new,
                sync.counts.new_pending,
                sync.counts.archived,
                sync.counts.accounts,
            )
        )

        if sync.investment_counts:
            investment_transactions, holdings = sync.investment_counts
            print(
                "%50s: %2d investment transactions, %d holdings"
                % ("", investment_transactions, holdings)
            )

        if sync.investment_error:
            print("%50s: investments unavailable: %s" % ("", sync.investment_error))

        if sync.plaid_error:
            import textwrap

            print("%50s: *** Plaid Error ***" % "")
            for i, line in enumerate(textwrap.wrap(str(sync.plaid_error), width=40)):
                print("%50s: %s" % ("", line))
            if isinstance(sync.plaid_error, plaidapi.PlaidAccountUpdateNeeded):
                print("%50s: *** re-run with: ***" % "")
                print("%50s: --update '%s'" % ("", account_name))
                print("%50s: to fix" % "")

    # check for any out of date accounts
    if sync_type == "date-range":
        for account_name, sync in results.items():
            if not sync.item_info:
                continue

            now = datetime.datetime.now(tz=datetime.timezone.utc)

            if (
                sync.item_info.ts_last_failed_update
                > sync.item_info.ts_last_successful_update
            ):
                print(
                    "%-50s: Last attempt failed!  Last failure: %s  Last success: %s"
                    % (
                        account_name,
                        sync.item_info.ts_last_failed_update,
                        sync.item_info.ts_last_successful_update,
                    )
                )
            elif sync.item_info.ts_last_successful_update < (
                now - datetime.timedelta(days=3)
            ):
                print(
                    "%-50s: Last successful update > 3 days ago!  Last failure: %s  Last success: %s"
                    % (
                        account_name,
                        sync.item_info.ts_last_failed_update,
                        sync.item_info.ts_last_successful_update,
                    )
                )


if __name__ == "__main__":
    main()
