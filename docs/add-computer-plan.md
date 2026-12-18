# Add computer

Start on **Your computers**. Show every computer registered to the signed-in account, including sleeping and offline machines. Offer **Add computer** once. If the account lookup fails, keep the retry screen. A returning user should never have to enroll a Mac just because it went to sleep.

## The three paths

| Situation | What the person sees | What Orchestrator does |
| --- | --- | --- |
| Same local network | Nearby computers by name. Select one and choose **Connect** or **Install & connect**. | An online account computer discovers advertised services. After selection, check access and installation. If access needs setup, offer instructions for Remote Login or a setup link to open on the target. |
| Already accessible over SSH | Pick a saved SSH host or choose **Add by address**. An alias or user@host is enough when its configuration supplies the rest. | Use the chosen source computer’s SSH configuration, including port and jump host. Verify the host identity and login, inspect the installation, then offer the appropriate action. Keep keys and credentials on the source. |
| Remote computer without SSH | Choose **Copy setup link** and open it on the target. The target shows the destination account and asks the person there to **Connect this computer**. | Open the installed app or guide installation, then have the target connect outbound. Show progress on the original screen. Keep manual code entry for cases where the browser and installer cannot hand off directly. |

A phone can start any flow. Show which online computer is doing discovery and allow switching when several have access to different networks. If none is online, make the setup link the primary action. That same path works for the first computer.

## What the list can promise

A nearby name or saved host is a candidate. Show installation status only after a successful check. Show **Already connected** for a verified account machine ID, including when several addresses lead to it. Never merge by display name or silently transfer a machine from another account. For bulk setup, **Connect selected** should list the selected targets and report progress and retries independently.

## Tailscale

When the source already uses Tailscale, accept a tailnet address in **Add by address**. Later, include visible tailnet peers among the suggestions. Use ordinary SSH over that network or Tailscale SSH where enabled and permitted. Seeing a peer establishes neither SSH permission nor Orchestrator ownership. The setup link remains available without a VPN subscription or network changes. [Tailscale SSH documentation](https://tailscale.com/docs/features/tailscale-ssh)

## Delivery and verification

1. Build the list and read-only checks first. Reuse the local discovery script and account machine list. Exercise nearby discovery, duplicate names, a saved but unreachable host, multiple source networks, and an offline registered Mac.
2. Connect one selected host end to end, then add bulk selection. Reuse worker installation where applicable and single-use account enrollment. Check for an existing installation and pairing before mutation. Stop on changed host keys or conflicting ownership. Confirm readiness from a fresh heartbeat. Exercise interrupted installs, concurrent clicks and retries after enrollment but before service startup.
3. Add the remote setup link. Bind the invitation to the initiating account, expire it, allow cancellation, and redeem it only after confirmation on the target. Opening or previewing the link must not consume it. Verify first-machine setup, an existing installation, forwarding, expiry, duplicate redemption, and returning to the initiating phone.
4. Add optional tailnet suggestions after the address flow works. Test a visible peer with SSH denied and one reachable through both local and tailnet addresses. Verify the full flow with two Macs before release.

Release criterion: the original screen shows the named computer online after successful setup. If setup stops earlier, it identifies the pending step and offers a specific action without restarting completed work.
