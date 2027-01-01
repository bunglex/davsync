"""Local bench commands. No HTTP or scheduler entry point."""

import click
import frappe


@click.command("davsync-push-one")
@click.option("--account", required=True, multiple=True, help="Exact CardDAV Account name.")
@click.option("--contact", required=True, multiple=True, help="Exact Contact document name.")
@click.option(
	"--expect-street",
	nargs=3,
	metavar="ROLE OLD NEW",
	help="Require only this home/work/other street change.",
)
@click.option("--approve", metavar="CODE", help="Approve the exact proposal from a previous preview.")
@click.option("--first-export", is_flag=True, help="Review first export to a push-enabled account.")
@click.pass_context
def push_one(ctx, account, contact, expect_street, approve, first_export):
	"""Review one linked update with push off, or an explicit first export. Only --approve permits a PUT."""
	from davsync.carddav import single

	site = ctx.parent.params.get("site") if ctx.parent else None
	if not site or site == "all" or ctx.obj.sites != [site]:
		raise click.UsageError("Specify one explicit --site.")
	if len(account) != 1 or len(contact) != 1:
		raise click.UsageError("Specify exactly one --account and one --contact.")
	frappe.init(site=site)
	try:
		frappe.connect()
		if first_export:
			if expect_street:
				raise single.Stop("Street corrections require an existing link.")
			return click.echo(single.first_export(account[0], contact[0], approve=approve))
		click.echo(single.push_one(account[0], contact[0], approve=approve, street=expect_street))
	except single.Stop as exc:
		raise click.ClickException(str(exc)) from None
	except Exception as exc:
		# DAV exceptions can contain mailbox URLs. Never print their contents.
		raise click.ClickException(
			f"Stopped ({type(exc).__name__}). Inspect the contact and intents read-only. Do not retry."
		) from None
	finally:
		frappe.destroy()


commands = [push_one]
