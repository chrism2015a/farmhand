# Farmhand

Takes paid orders from one or more WooCommerce shops, queues the right plates in Bambuddy, tracks the prints, and marks orders complete with tracking.

Needs Bambuddy 1.3.0 or newer (tested with 1.4.1) and WooCommerce over HTTPS (tested with 11.4.1).

## Install

In a Debian 12+ LXC, as root:

    unzip farmhand.zip && cd farmhand && sh install.sh

Or with Docker: `docker compose up -d --build`, then `docker compose logs farmhand` for the setup code.

Open `http://<address>:8095`, enter the setup code and choose a password. To update, run the same command from the new version. Your data stays.

## Connect

1. **Bambuddy**: Settings, API Keys, new key with **Read status** and **Queue**, plus **Send notifications** for messages. If Bambuddy has logins on, create the key as an admin.
2. **WooCommerce**: Settings, Advanced, REST API, new key with **Read/Write**.
3. Enter both in Farmhand's Settings. Orders in *processing* come in straight away and wait in To do.

Farmhand only makes outgoing connections, so nothing needs opening on the firewall. New orders arrive within about two minutes; Settings has the interval, and shows how many requests each shop got and how fast it answered.

## First orders

1. In Products, set up what each product or variation prints: a sliced file (`.gcode.3mf`) from Bambuddy's library, the plate, and how many good pieces it yields. A product can use several parts. For each part you choose a printer, or any of a model, and a filament from what those printers have loaded. If the filament isn't loaded, a print for any printer of a model waits for it; one for a fixed printer is held in Bambuddy until you load it and press Start. Use a separate part for each colour, because pieces of one part are interchangeable on the shelf.
2. In To do, press Send on an order and check Bambuddy's queue.
3. When that looks right, switch on **Send paid orders automatically**.

## Lithophanes made to order

For shops with the Photo to Lithophane plugin (1.1.0 or newer). There is nothing to set up under Products. The Bambuddy key also needs **Manage library**.

1. A paid order comes in. Farmhand fetches its 3MF from the shop, checks that it's whole and puts it in Bambuddy's library, in the folder **Lithophanes**. The file name starts with the order number.
2. Slice it in Bambuddy. Farmhand finds the result and links it to the order. Slice again as often as you like before you send: the newest is used. If you slice elsewhere, upload the result and use **Choose a sliced file** in To do.
3. Check it in To do and press Send. A lithophane never prints before you do, also with "Send paid orders automatically" on.

For colour, slice with cyan, magenta, yellow and white in the slots set in the plugin, and with the layer heights it gives. Farmhand warns when a colour file uses only one filament.

If the shop or Bambuddy can't be reached, Farmhand tries again, at most every 30 minutes. The files stay in Bambuddy's library until you delete them there. They show customers' photos, so clear the folder now and then.

## How it behaves

- **Stock.** All pieces of a part share one shelf. Spare pieces from a plate go to the next order. Oldest order first.
- **Failed prints** are never repeated by themselves. The order goes to To do, where you print what's missing or mark it as printed. A plate counts as good when Bambuddy says completed; if pieces are bad, lower the count under Parts and stock.
- **Prints for the shelf** wait in To do until you enter how many are good.
- **Local pickup** orders have their own list in To pack.
- **Printer and filament for one print**: "Choose printer and filament" in To do, or Print under Parts and stock. If an order gets another filament than its part is set to, its pieces are printed for it alone and never mixed with the stock. Settings can make Farmhand ask every time.
- **Personalised items** (any buyer option that isn't the variation) stop in To do.
- **Virtual products**, such as e-gift cards, are ignored.
- **Cancelled or changed in the shop**: Farmhand asks what to do with plates still queued.
- **Shipping** sets the order to *completed*. Tracking goes into the Shipment Tracking or Advanced Shipment Tracking plugin if the shop has one, otherwise into an order note emailed to the buyer.
- **Privacy.** Names, emails and addresses are not stored, only the country. Buyer options, such as a name to print, are.

Not included: split shipments, postage labels, Shopify and Etsy.

## FilaMan

Optional. Create a key in FilaMan under Settings, API Keys, and enter it with FilaMan's address in Farmhand's Settings. The filament picker then shows the grams left on each spool, and the Filament page compares the queue with your stock. Printers are matched by name; change that in Settings if the names differ.

Farmhand never writes to FilaMan. FilaMan's own Bambuddy plugin takes off what each print used, so that plugin has to be set up for the weights to be right. Tested with FilaMan System as of 1 January 2027.

### Stock in the shop that follows your filament

With the Filament Stock plugin (1.1 or newer) in the shop, Farmhand tells it how many pieces of each order line exist, within about half a minute of a plate finishing or of taking them off the shelf. The plugin then stops holding filament back for them. There is nothing to switch on: Farmhand looks for the plugin every hour, or at once when you press "Save and test" on the shop. The shop's API key has to be Read/Write, as it already is.

## Behind Nginx Proxy Manager, and in Bambuddy's sidebar

Point a proxy host at port 8095 and use HTTPS. Then add that address in Bambuddy under Settings, Sidebar Links, and as "Address of Farmhand" in Farmhand's Settings.

- **The sidebar page stays blank or is refused**: Farmhand only lets itself be shown by Bambuddy. If you open Bambuddy at another address than the one Farmhand connects to (a domain instead of an IP, say), add it under "Other addresses you open Bambuddy at".
- **Bambuddy is on HTTPS**: Farmhand has to be too, or the browser blocks it.

You sign in once in the sidebar, separately from Farmhand in its own tab.

## Backup

Everything is in `/var/lib/farmhand` (Docker: the `farmhand_data` volume). Keep `secret.key` with the database: it decrypts the saved API keys.

Forgotten password: stop Farmhand, run
`python3 -c "import sqlite3; c=sqlite3.connect('/var/lib/farmhand/farmhand.db'); c.execute(\"DELETE FROM settings WHERE k='password'\"); c.commit()"`,
start it again and use the setup code.

## Develop

    python3 -m venv venv && venv/bin/pip install -r requirements.txt pytest
    venv/bin/uvicorn app.main:app --port 8095
    venv/bin/python -m pytest

`app/engine.py` holds the rules, `app/worker.py` the syncing, `app/designs.py` the print files that come with an order, `app/woo.py` and `app/bambuddy.py` the APIs. Fonts: Barlow, SIL Open Font License.
