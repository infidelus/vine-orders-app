from flask import Flask, render_template, request, redirect, url_for, jsonify, Response
import random
import re
import io
import logging
import requests
import sqlite3
import os
import threading
import time
from urllib.parse import urlparse, quote
from bs4 import BeautifulSoup
from datetime import datetime, timedelta, date
import markdown
import csv

app = Flask(__name__)

# Set up logging
logging.basicConfig(level=logging.INFO)

DATABASE = 'vine_orders.db'

# Backups are optional and switched on from the Settings page.  These are the
# starting values until you change them there.
DEFAULT_BACKUP_DIR = 'backups'   # A 'backups' folder inside the app's folder
DEFAULT_BACKUP_KEEP = 14

# Vine items become legally yours six months after the review date
OWNERSHIP_DAYS = 180

# Vine asks for a review within 30 days of receiving an item.  The due date is
# worked out from the delivery date once an order is marked as delivered, or
# from the order date until then.  The dashboard warns about reviews falling
# due within the next DUE_SOON_DAYS days.
REVIEW_DUE_DAYS = 30
DUE_SOON_DAYS = 7

# --- Amazon Vine's rules ---
# From 6 January 2027 Amazon evaluates the most recent 180 days on a rolling
# basis (instead of fixed review periods), raises the minimum percentage of
# orders you must review from 60% to 80%, and checks that items have been
# delivered before they are reviewed.  The app switches over by itself on
# that date.
VINE_2027_RULES_START = date(2027, 1, 6)
ROLLING_PERIOD_DAYS = 180
RECENT_PERIOD_DAYS = 90          # Amazon's account warnings look at roughly the last 3 months
GOLD_MIN_ORDERS = 80
GOLD_MIN_PERCENT = 90
MIN_PERCENT_BEFORE_2027 = 60
MIN_PERCENT_FROM_2027 = 80
# When the delivery tracking was added, unreviewed orders from this many days
# back were marked as awaiting delivery (anything older is assumed delivered)
DELIVERY_TRACKING_LOOKBACK_DAYS = 14


def vine_today():
    """Today's date (a separate function so the tests can pretend it's another day)."""
    return datetime.now().date()


def new_vine_rules():
    """True from 6 January 2027, when Amazon's new Vine rules start."""
    return vine_today() >= VINE_2027_RULES_START


def minimum_review_percent():
    return MIN_PERCENT_FROM_2027 if new_vine_rules() else MIN_PERCENT_BEFORE_2027

# Desktop browsers only.  Mobile user agents make Amazon serve a completely
# different page layout, which the price and title look-ups below don't expect.
# A useful page for the current user agents is https://www.whatismybrowser.com/guides/the-latest-user-agent/
USER_AGENTS = [
    'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/142.0.0.0 Safari/537.36',
    'Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/142.0.0.0 Safari/537.36',
    'Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/142.0.0.0 Safari/537.36',
    'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/142.0.0.0 Safari/537.36 Edg/142.0.0.0',
    'Mozilla/5.0 (Windows NT 10.0; Win64; x64; rv:145.0) Gecko/20100101 Firefox/145.0',
    'Mozilla/5.0 (X11; Linux x86_64; rv:145.0) Gecko/20100101 Firefox/145.0',
    'Mozilla/5.0 (Macintosh; Intel Mac OS X 15_7) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/26.0 Safari/605.1.15',
]

# Sending only a User-Agent looks very unlike a real browser, so send the
# other headers a browser normally includes as well
BASE_HEADERS = {
    'Accept': 'text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,*/*;q=0.8',
    'Accept-Language': 'en-GB,en;q=0.9',
    'Upgrade-Insecure-Requests': '1',
    'DNT': '1',
}

# Places Amazon puts the main "price to pay", most reliable first.  Amazon
# changes its layout from time to time, so if prices stop being found this
# is the list to update.
PRICE_SELECTORS = [
    '#corePriceDisplay_desktop_feature_div .priceToPay',
    '#corePriceDisplay_desktop_feature_div .a-price',
    '#corePrice_feature_div .a-price',
    '#corePrice_desktop .a-price',
    '#apex_desktop .priceToPay',
    '#apex_desktop .a-price',
    '#booksHeaderSection .a-price',
    '#tmmSwatches .a-button-selected .a-color-price',
    '#kindle-price',
    '#price_inside_buybox',
    '#newBuyBoxPrice',
    '#priceblock_ourprice',
    '#priceblock_dealprice',
    '#price',
]

# Short links (e.g. from the Amazon app's Share button) that need following
SHORT_LINK_HOSTS = ('amzn.eu', 'amzn.to', 'a.co', 'amzn.asia')

# Product codes (ASINs) are 10 letters/digits and appear after /dp/, /gp/product/ etc.
ASIN_PATTERN = re.compile(r'/(?:dp|gp/product|gp/aw/d|product|exec/obidos/ASIN)/([A-Z0-9]{10})(?:[/?#]|$)', re.I)


def extract_asin(url):
    """Return the product code (ASIN) from an Amazon URL, or None."""
    match = ASIN_PATTERN.search(url or '')
    return match.group(1).upper() if match else None


def normalise_amazon_url(url):
    """
    Turn a long Amazon URL (full of tracking codes) into the short, tidy
    https://www.amazon.co.uk/dp/ASIN form.  This is both nicer to store and
    makes it easy to spot if you've already added the same item.
    Returns (tidy_url, asin).  If no ASIN can be found the URL is returned unchanged.
    """
    url = (url or '').strip()
    if url and not url.startswith(('http://', 'https://')):
        url = 'https://' + url

    asin = extract_asin(url)
    if not asin:
        return url, None

    host = urlparse(url).netloc.lower()
    # Keep the same Amazon country site (co.uk, com, de...) the link was for
    if not host.startswith('www.') and host.startswith('amazon.'):
        host = 'www.' + host
    if 'amazon.' not in host:
        host = 'www.amazon.co.uk'
    return f'https://{host}/dp/{asin}', asin


def parse_price(text):
    """
    Turn price text such as '£1,299.99', '12,99 €' or '£15.00 - £20.00'
    into a number.  Returns None if no sensible price can be found.
    """
    if not text:
        return None
    # For a price range, use the first (lowest) price
    match = re.search(r'\d[\d.,\s]*', text)
    if not match:
        return None
    number = re.sub(r'\s', '', match.group(0)).rstrip('.,')

    if ',' in number and '.' in number:
        # Whichever comes last is the decimal point
        if number.rfind(',') > number.rfind('.'):
            number = number.replace('.', '').replace(',', '.')
        else:
            number = number.replace(',', '')
    elif ',' in number:
        # '12,99' is a decimal comma; '1,299' is a thousands separator
        if re.search(r',\d{2}$', number):
            number = number.replace(',', '.')
        else:
            number = number.replace(',', '')

    try:
        price = float(number)
    except ValueError:
        return None
    return price if price > 0 else None


def price_from_element(element):
    """Read a price from one of Amazon's price elements."""
    # The hidden 'a-offscreen' span holds the full price as text (e.g. '£12.99')
    offscreen = element.select_one('.a-offscreen')
    if offscreen and offscreen.get_text(strip=True):
        return parse_price(offscreen.get_text(strip=True))

    # Newer layouts sometimes leave that empty and split the price into parts
    whole = element.select_one('.a-price-whole')
    if whole:
        fraction = element.select_one('.a-price-fraction')
        whole_text = re.sub(r'[^\d]', '', whole.get_text())
        fraction_text = re.sub(r'[^\d]', '', fraction.get_text()) if fraction else '00'
        return parse_price(f'{whole_text}.{fraction_text or "00"}')

    return parse_price(element.get_text(' ', strip=True))


def find_price(soup):
    """Try each known price location in turn."""
    for selector in PRICE_SELECTORS:
        for element in soup.select(selector):
            # Skip per-unit prices such as '£2.50 / 100 g' and crossed-out RRPs
            classes = ' '.join(element.get('class', []))
            if 'a-text-price' in classes or element.find_parent(class_='pricePerUnit'):
                continue
            price = price_from_element(element)
            if price:
                logging.info(f"Price {price} found using '{selector}'")
                return price

    # Some pages keep the price in a hidden form field
    for field_id in ('twister-plus-price-data-price', 'attach-base-product-price'):
        field = soup.find('input', id=field_id)
        if field and parse_price(field.get('value')):
            logging.info(f"Price found in hidden field '{field_id}'")
            return parse_price(field.get('value'))

    return None


# Pictures are stored as the address of a small version of Amazon's own image
# (nothing is downloaded or saved on the server).  Amazon resizes its images on
# request using a code in the address, e.g. ._AC_SL160_ = at most 160 pixels.
THUMBNAIL_SIZE_CODE = '._AC_SL160_'
# In a browser, Amazon sometimes adds an extra section before /images/I/
# (e.g. /images/W/WEBP_402378-T1/images/I/...), so anything is allowed there.
AMAZON_IMAGE_PATTERN = re.compile(
    r'^https://(?:m\.media-amazon\.com|images-[a-z]+\.ssl-images-amazon\.com|[a-z0-9-]+\.media-amazon\.com)'
    r'(?:/[^?#]*?)?(/images/I/[^./?#]+)(?:\.[^/?#]*?)?\.(jpg|jpeg|png|webp|gif)(?:[?#].*)?$', re.I)


def thumbnail_url(image_url):
    """
    Turn any Amazon product image address into the address of a small
    (160 pixel) version.  Returns None if it isn't an Amazon product image,
    so only Amazon picture addresses are ever stored.
    """
    match = AMAZON_IMAGE_PATTERN.match((image_url or '').strip())
    if not match:
        return None
    return f"https://m.media-amazon.com{match.group(1)}{THUMBNAIL_SIZE_CODE}.{match.group(2).lower()}"


def find_image(soup):
    """Find the main product picture and return the small version's address."""
    for element_id in ('landingImage', 'imgBlkFront', 'ebooksImgBlkFront', 'main-image'):
        tag = soup.find(id=element_id)
        if tag:
            for attribute in ('data-old-hires', 'src'):
                small = thumbnail_url(tag.get(attribute))
                if small:
                    return small
            # Some pages list the image sizes in a data attribute instead
            for candidate in re.findall(r'"(https://[^"]+)"', tag.get('data-a-dynamic-image', '')):
                small = thumbnail_url(candidate)
                if small:
                    return small

    meta = soup.find('meta', attrs={'property': 'og:image'})
    if meta:
        return thumbnail_url(meta.get('content'))
    return None


def find_title(soup):
    """Find the product title, falling back to the page's meta data."""
    for element_id in ('productTitle', 'ebooksProductTitle', 'title'):
        tag = soup.find(id=element_id)
        if tag and tag.get_text(strip=True):
            return ' '.join(tag.get_text().split())

    for attrs in ({'name': 'title'}, {'property': 'og:title'}):
        meta = soup.find('meta', attrs=attrs)
        if meta and meta.get('content'):
            return tidy_page_title(meta['content'])

    if soup.title and soup.title.string:
        return tidy_page_title(soup.title.string)
    return ''


def tidy_page_title(title):
    """Strip the 'Amazon.co.uk: ' prefix and ': Amazon.co.uk: Category' suffix."""
    title = ' '.join(title.split())
    title = re.sub(r'^Amazon\.[a-z.]+\s*:\s*', '', title, flags=re.I)
    title = re.split(r'\s*:\s*Amazon\.[a-z.]+', title, flags=re.I)[0]
    # A bare 'Amazon.co.uk' title means we didn't get a product page at all
    return '' if re.fullmatch(r'Amazon\.[a-z.]+', title, flags=re.I) else title


def looks_blocked(response, soup):
    """
    Amazon often answers automated requests with a 'Continue shopping' or
    'Enter the characters you see' page.  It can arrive with a normal 200
    status, so it has to be recognised by its content.

    Note: Amazon's other pages (including 'page not found') also contain a note
    about automated access, so that alone mustn't be taken as a block - only
    the robot check's own form and wording count.
    """
    if response.status_code == 429:
        return True
    if soup.find(id='productTitle'):
        return False
    text = response.text
    return ('validateCaptcha' in text
            or 'Type the characters you see' in text
            or 'Enter the characters you see' in text
            or 'Sorry, we just need to make sure you' in text
            or response.status_code == 503)


def looks_not_found(response, soup):
    """Amazon's 'page not found' page (the product has been removed, or the link is wrong)."""
    if response.status_code in (404, 410):
        return True
    if soup.find(id='productTitle'):
        return False
    text = response.text
    return ("couldn't find that page" in text
            or 'not a functioning page on our site' in text)


def scrape_price_and_description(url):
    """
    Fetch an Amazon product page and pull out the title and price.
    Always returns a dictionary with 'description', 'price' (a number or None),
    'image_url', 'url', 'asin', a 'status' and, if something went wrong, a
    human-readable 'message'.  The status is one of:
        'ok'        - the product page was read
        'blocked'   - Amazon served its bot-check page instead
        'not_found' - Amazon says the page doesn't exist (product removed)
        'error'     - Amazon couldn't be reached, or sent an unexpected error
    """
    session = requests.Session()
    session.headers.update(BASE_HEADERS)
    session.headers['User-Agent'] = random.choice(USER_AGENTS)

    result = {'description': '', 'price': None, 'image_url': None, 'url': url, 'asin': None,
              'message': '', 'status': 'error'}

    try:
        # Follow short links first so we can find the product code
        if urlparse(url if '://' in url else 'https://' + url).netloc.lower() in SHORT_LINK_HOSTS:
            response = session.get(url if '://' in url else 'https://' + url, timeout=10, allow_redirects=True)
            url = response.url

        tidy_url, asin = normalise_amazon_url(url)
        result['url'] = tidy_url
        result['asin'] = asin
        logging.info(f"Fetching {tidy_url} using User-Agent: {session.headers['User-Agent']}")

        response = session.get(tidy_url, timeout=10)
        soup = BeautifulSoup(response.text, 'html.parser')

        # Check for a removed product first: its page also mentions automated
        # access, which could otherwise be mistaken for the robot check
        if looks_not_found(response, soup):
            result['message'] = "Amazon says that page doesn't exist - the product may have been removed."
            result['status'] = 'not_found'
            return result

        if looks_blocked(response, soup):
            logging.warning("Amazon returned its bot-check page rather than the product")
            result['status'] = 'blocked'
            result['message'] = ("Amazon didn't show the product page (it served its 'are you a robot?' "
                                 "page instead). Try again in a minute, or use the 'Add to Vine Orders' "
                                 "browser button while you're on the Amazon page.")
            return result

        response.raise_for_status()
        result['status'] = 'ok'

        result['description'] = find_title(soup)
        result['price'] = find_price(soup)
        result['image_url'] = find_image(soup)
        logging.info(f"Description: {result['description']!r}  Price: {result['price']}")

        if not result['description']:
            result['message'] = "Couldn't find the product details on that page."
        elif result['price'] is None:
            result['message'] = ("Found the product but not a price - Vine items often have no price "
                                 "until they go on general sale, so you may need to enter it yourself.")
        return result

    except requests.RequestException as e:
        logging.error(f"Error fetching URL {url}: {e}")
        result['message'] = f"Couldn't reach Amazon ({e.__class__.__name__}). Please try again."
        return result


def find_existing_orders(asin, url):
    """Return any orders already in the database for the same product."""
    conn = get_db_connection()
    if asin:
        rows = conn.execute('SELECT id, date_ordered FROM orders WHERE url LIKE ? ORDER BY date_ordered DESC',
                            (f'%{asin}%',)).fetchall()
    else:
        rows = conn.execute('SELECT id, date_ordered FROM orders WHERE url = ? ORDER BY date_ordered DESC',
                            (url,)).fetchall()
    conn.close()
    return [{'id': row['id'], 'date_ordered': datetimeformat(row['date_ordered'])} for row in rows]


@app.route('/fetch-product-info', methods=['POST'])
def fetch_product_info():
    data = request.get_json(silent=True) or {}
    url = (data.get('url') or '').strip()

    if not url:
        logging.warning("No URL provided in request.")
        return jsonify({"message": "Please paste a product URL first."}), 400

    product_info = scrape_price_and_description(url)
    product_info['existing'] = find_existing_orders(product_info['asin'], product_info['url'])
    return jsonify(product_info)


# Check whether a product is already in the database (used after the browser button)
@app.route('/check-existing')
def check_existing():
    url, asin = normalise_amazon_url(request.args.get('url', ''))
    return jsonify({'existing': find_existing_orders(asin, url) if url else []})


# The browser button ("bookmarklet").  When clicked on an Amazon product page it
# reads the title, price and picture straight from the page you are looking at - so
# Amazon's bot checks never come into it - then opens this app with the
# 'Add a New Order' form already filled in.  {app_url} is filled in when the
# dashboard is shown.
BOOKMARKLET_JS = """(function(){
var d=document,q=function(s){return d.querySelector(s);};
var t=q('#productTitle')||q('#ebooksProductTitle');
var title=t?t.textContent.trim().replace(/\\s+/g,' '):d.title;
var sels=['#corePriceDisplay_desktop_feature_div .priceToPay .a-offscreen','#corePriceDisplay_desktop_feature_div .a-price .a-offscreen','#corePrice_feature_div .a-price .a-offscreen','#corePrice_desktop .a-price .a-offscreen','#apex_desktop .a-price .a-offscreen','#kindle-price','#price_inside_buybox','#priceblock_ourprice','#price'];
var price='';
for(var i=0;i<sels.length&&!price;i++){var e=q(sels[i]);if(e&&e.textContent.trim()){price=e.textContent.trim();}}
var a=q('#ASIN'),m=location.href.match(/\\/(?:dp|gp\\/product)\\/([A-Z0-9]{10})/i);
var asin=a?a.value:(m?m[1]:'');
var url=asin?location.origin+'/dp/'+asin:location.href;
var image='',ok=function(s){return s&&s.indexOf('http')===0&&s.indexOf('/images/I/')>0;};
var ims=d.querySelectorAll('#landingImage,#imgBlkFront,#ebooksImgBlkFront,#imgTagWrapperId img,#main-image-container img,#imageBlock img,#main-image');
for(var j=0;j<ims.length&&!image;j++){var im=ims[j],c=[im.getAttribute('data-old-hires'),im.currentSrc,im.getAttribute('src')];
try{c=c.concat(Object.keys(JSON.parse(im.getAttribute('data-a-dynamic-image')||'{}')));}catch(x){}
for(var k=0;k<c.length&&!image;k++){if(ok(c[k])){image=c[k];}}}
if(!image){var og=q('meta[property="og:image"]');if(og&&ok(og.content)){image=og.content;}}
window.open('{app_url}?v={version}&url='+encodeURIComponent(url)+'&description='+encodeURIComponent(title)+'&price='+encodeURIComponent(price)+'&image='+encodeURIComponent(image),'_blank');
})();"""


# Bumped whenever the browser button's code changes, so the app can tell
# when someone is still using an old copy in their bookmarks bar
BOOKMARKLET_VERSION = '3'


def build_bookmarklet(app_url):
    """Return the javascript: link for the browser button, pointing at this app."""
    js = BOOKMARKLET_JS.replace('{app_url}', app_url).replace('{version}', BOOKMARKLET_VERSION)
    js = ''.join(line.strip() for line in js.splitlines())
    return 'javascript:' + quote(js, safe="(){}[]'=+:;,.!?/*&|<>-_~")


# Function to get a database connection
def get_db_connection():
    conn = sqlite3.connect(DATABASE)
    conn.row_factory = sqlite3.Row  # Ensure rows behave like dictionaries
    return conn


def review_due_info(date_ordered, review_date, date_delivered=None):
    """
    Work out when an unreviewed item's review is due and whether it's
    'overdue', 'due_soon' or neither.  The due date counts from the delivery
    date if one has been recorded, otherwise from the order date.
    Returns (due_date, status), or (None, None) once the item has been reviewed.
    """
    start = date_delivered or date_ordered
    if review_date or not start:
        return None, None
    try:
        due = datetime.strptime(start, '%Y-%m-%d').date() + timedelta(days=REVIEW_DUE_DAYS)
    except ValueError:
        return None, None
    today = vine_today()
    if due < today:
        return due, 'overdue'
    if due <= today + timedelta(days=DUE_SOON_DAYS):
        return due, 'due_soon'
    return due, None


# The review due date in SQL: 30 days from the delivery date if recorded,
# otherwise from the order date
DUE_DATE_SQL = f"date(COALESCE(NULLIF(date_delivered, ''), date_ordered), '+{REVIEW_DUE_DAYS} days')"


def review_due_conditions():
    """SQL conditions (and their values) picking out overdue and due-soon reviews."""
    today = vine_today()
    overdue = (f"review_date IS NULL AND {DUE_DATE_SQL} < ?", [today.isoformat()])
    due_soon = (f"review_date IS NULL AND {DUE_DATE_SQL} BETWEEN ? AND ?",
                [today.isoformat(), (today + timedelta(days=DUE_SOON_DAYS)).isoformat()])
    return overdue, due_soon


def review_reminder_counts(cursor):
    """Return (overdue, due_soon, awaiting_delivery) counts."""
    (overdue_sql, overdue_params), (due_soon_sql, due_soon_params) = review_due_conditions()
    overdue = cursor.execute(f'SELECT COUNT(*) FROM orders WHERE {overdue_sql}', overdue_params).fetchone()[0]
    due_soon = cursor.execute(f'SELECT COUNT(*) FROM orders WHERE {due_soon_sql}', due_soon_params).fetchone()[0]
    awaiting = cursor.execute('SELECT COUNT(*) FROM orders WHERE awaiting_delivery = 1').fetchone()[0]
    return overdue, due_soon, awaiting


def review_stats(cursor, start, end):
    """
    Orders placed and reviews written between two yyyy-mm-dd dates
    (inclusive), and the reviews as a percentage of the orders - the same
    way Amazon describes its figure.  Reviews written in the period for
    older orders can take it over 100%, so it's capped there.
    """
    ordered = cursor.execute('SELECT COUNT(*) FROM orders WHERE date_ordered BETWEEN ? AND ?',
                             (start, end)).fetchone()[0]
    reviewed = cursor.execute('SELECT COUNT(*) FROM orders WHERE review_date BETWEEN ? AND ?',
                              (start, end)).fetchone()[0]
    percent = min(100.0, reviewed / ordered * 100) if ordered else 0.0
    return ordered, reviewed, percent


def review_status(ordered, percent):
    """
    How the figures compare with Amazon's rules.  Returns (colour, text):
    green for Gold, amber for above the minimum, red for below it.
    """
    minimum = minimum_review_percent()
    if ordered == 0:
        return 'inherit', "No orders in this period yet."
    if ordered >= GOLD_MIN_ORDERS and percent >= GOLD_MIN_PERCENT:
        return 'green', f"Meeting the Gold requirements ({GOLD_MIN_ORDERS}+ orders and {GOLD_MIN_PERCENT}%+ reviewed)."
    if percent >= minimum:
        needs = []
        if ordered < GOLD_MIN_ORDERS:
            needs.append(f"{GOLD_MIN_ORDERS - ordered} more order{'s' if GOLD_MIN_ORDERS - ordered != 1 else ''}")
        if percent < GOLD_MIN_PERCENT:
            needs.append(f"{GOLD_MIN_PERCENT}% reviewed")
        return '#e67e22', f"Above the {minimum}% minimum. Gold needs {' and '.join(needs)}."
    return 'red', f"Below the {minimum}% minimum - your account could be placed under review."


def evaluation_window():
    """
    The evaluation period as (start, end, rolling), with yyyy-mm-dd dates.
    From 6 January 2027 it's the most recent 180 days; before that it's the
    fixed period entered on the dashboard.
    """
    today = vine_today()
    if new_vine_rules():
        start = today - timedelta(days=ROLLING_PERIOD_DAYS - 1)
        return start.isoformat(), today.isoformat(), True
    conn = get_db_connection()
    row = conn.execute('SELECT start_date, end_date FROM review_periods ORDER BY id DESC LIMIT 1').fetchone()
    conn.close()
    if row:
        return row['start_date'], row['end_date'], False
    return None, None, False


# The tabs at the top of the orders page, in order: (filter name, label)
ORDER_FILTERS = [
    ('all', 'All Orders'),
    ('awaiting_delivery', 'Awaiting Delivery'),
    ('awaiting', 'Awaiting Review'),
    ('overdue', 'Overdue'),
    ('due_soon', 'Due Soon'),
    ('reviewed', 'Reviewed'),
    ('legally_mine', 'Legally Mine'),
    ('sold', 'Sold'),
]


# Custom filter for formatting datetime in dd/mm/yyyy format
@app.template_filter('datetimeformat')
def datetimeformat(value, days=0, format='%d/%m/%Y'):
    if value:
        try:
            date_obj = datetime.strptime(value, '%Y-%m-%d')
        except (TypeError, ValueError):
            # Not a yyyy-mm-dd date (e.g. 'Complete'), so return it unchanged
            return value
        date_obj += timedelta(days=days)  # Add the specified number of days
        return date_obj.strftime(format)
    return value  # In case value is None, return it unchanged


# --- Settings (stored in the database's 'settings' table) ---

def get_setting(key, default=None):
    """Read one setting, or return the default if it hasn't been set."""
    conn = get_db_connection()
    row = conn.execute('SELECT value FROM settings WHERE key = ?', (key,)).fetchone()
    conn.close()
    return row['value'] if row else default


def set_setting(key, value):
    conn = get_db_connection()
    conn.execute('INSERT OR REPLACE INTO settings (key, value) VALUES (?, ?)', (key, str(value)))
    conn.commit()
    conn.close()


def backup_settings():
    """Return (enabled, folder, number_to_keep) from the saved settings."""
    enabled = get_setting('backup_enabled', '0') == '1'
    folder = get_setting('backup_dir', DEFAULT_BACKUP_DIR)
    try:
        keep = max(1, int(get_setting('backup_keep', DEFAULT_BACKUP_KEEP)))
    except ValueError:
        keep = DEFAULT_BACKUP_KEEP
    return enabled, os.path.abspath(folder), keep


def check_backup_folder(folder):
    """
    Make sure a backup folder exists and can be written to.
    Returns an error message, or None if all is well.
    """
    try:
        os.makedirs(folder, exist_ok=True)
        test_file = os.path.join(folder, '.vine_write_test')
        with open(test_file, 'w') as f:
            f.write('test')
        os.remove(test_file)
    except OSError as e:
        return f"Can't use that folder: {e.strerror or e}"
    return None


# --- Backups ---

def list_backups(folder):
    """Return the backup files in a folder, newest first."""
    if not os.path.isdir(folder):
        return []
    names = [name for name in os.listdir(folder)
             if name.startswith('vine_orders-') and name.endswith('.db')]
    return sorted(names, reverse=True)


def copy_database(target_path):
    """
    Copy the database to target_path using SQLite's own backup method, which
    is safe even if the app is in the middle of saving something.  It writes
    to a temporary name first, so a half-finished copy is never mistaken for
    a good one.
    """
    temp_path = target_path + '.tmp'
    source = sqlite3.connect(DATABASE)
    target = sqlite3.connect(temp_path)
    with target:
        source.backup(target)
    target.close()
    source.close()
    os.replace(temp_path, target_path)


def backup_database(force=False):
    """
    Make today's backup (if backups are switched on and there isn't one
    already), then delete the oldest backups beyond the number to keep.
    force=True makes a backup now even if switched off or one exists today.
    Returns the backup's file name, or None if nothing was done.
    """
    enabled, folder, keep = backup_settings()
    if not (enabled or force) or not os.path.exists(DATABASE):
        return None

    os.makedirs(folder, exist_ok=True)
    backup_name = f"vine_orders-{datetime.now().strftime('%Y-%m-%d')}.db"
    backup_path = os.path.join(folder, backup_name)

    if force or not os.path.exists(backup_path):
        copy_database(backup_path)
        logging.info(f"Backup saved: {backup_path}")

    # Remove the oldest backups beyond the number we're keeping
    for old_name in list_backups(folder)[keep:]:
        os.remove(os.path.join(folder, old_name))
        logging.info(f"Old backup removed: {old_name}")

    return backup_name


def backup_loop():
    """Runs in the background: checks once an hour whether today's backup is due."""
    while True:
        try:
            backup_database()
        except Exception as e:
            logging.error(f"Automatic backup failed: {e}")
        time.sleep(60 * 60)


# Function to initialise the database and apply any schema migrations
def init_db():
    conn = get_db_connection()
    cursor = conn.cursor()

    # Create the orders table
    cursor.execute('''
        CREATE TABLE IF NOT EXISTS orders (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            url TEXT,
            description TEXT,
            price REAL,
            date_ordered TEXT,
            review_due_date TEXT,
            review_date TEXT,
            review TEXT
        )
    ''')

    # Create the settings table (used for the backup options)
    cursor.execute('''
        CREATE TABLE IF NOT EXISTS settings (
            key TEXT PRIMARY KEY,
            value TEXT
        )
    ''')

    # Create the review_periods table
    cursor.execute('''
        CREATE TABLE IF NOT EXISTS review_periods (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            start_date TEXT NOT NULL,
            end_date TEXT NOT NULL
        )
    ''')

    # --- Migrations for existing databases ---
    # Add any columns from newer versions that are not already present
    cursor.execute('PRAGMA table_info(orders)')
    existing_columns = {row['name'] for row in cursor.fetchall()}

    new_columns = {
        # Sales tracking (added in v2.0)
        'date_sold': 'TEXT',
        'sale_price': 'REAL',
        'sale_platform': 'TEXT',
        'sale_fees': 'REAL',
        # Address of a small product picture on Amazon (added in v2.2)
        'image_url': 'TEXT',
        # Date the picture catch-up looked for a picture and found none (v2.3)
        'image_checked': 'TEXT',
        # Delivery tracking (v2.4): the date an order arrived, and whether it's
        # still on its way (1) or has been delivered (0)
        'date_delivered': 'TEXT',
        'awaiting_delivery': 'INTEGER NOT NULL DEFAULT 0',
    }
    for column_name, column_type in new_columns.items():
        if column_name not in existing_columns:
            cursor.execute(f'ALTER TABLE orders ADD COLUMN {column_name} {column_type}')
            logging.info(f"Migration: added column '{column_name}' to orders table")

    if 'awaiting_delivery' not in existing_columns:
        # Delivery tracking is new, so the app doesn't know which orders have
        # arrived.  Older orders are assumed delivered (date not recorded);
        # unreviewed orders from the last couple of weeks are marked as
        # awaiting delivery, to be ticked off as they arrive.
        cursor.execute(f'''
            UPDATE orders SET awaiting_delivery = 1
            WHERE review_date IS NULL
              AND date_ordered >= date('now', '-{DELIVERY_TRACKING_LOOKBACK_DAYS} days')
        ''')
        logging.info(f"Migration: {cursor.rowcount} recent orders marked as awaiting delivery")

    # Data tidy-up: prices stored as empty strings should be NULL so they
    # display consistently as 'N/A' rather than confusing the SUM() stats
    cursor.execute("""
        UPDATE orders SET price = NULL
        WHERE typeof(price) = 'text' AND trim(price) = ''
    """)
    # Any remaining text prices are converted to real numbers
    cursor.execute("""
        UPDATE orders SET price = CAST(price AS REAL)
        WHERE typeof(price) = 'text'
    """)

    # Check if review_periods is empty and insert a default period if necessary
    cursor.execute('SELECT COUNT(*) FROM review_periods')
    count = cursor.fetchone()[0]
    if count == 0:
        # Insert a default review period
        cursor.execute('''
            INSERT INTO review_periods (start_date, end_date)
            VALUES (DATE('now', 'start of month'), DATE('now', 'start of month', '+1 month', '-1 day'))
        ''')

    conn.commit()
    conn.close()


# Initialise the database, then start the daily backup checks (which do
# nothing unless backups are switched on in Settings)
init_db()
threading.Thread(target=backup_loop, daemon=True, name='daily-backup').start()


# Figures for a fixed review period, used when the period is edited on the
# dashboard (only before 6 January 2027 - after that the period is rolling)
@app.route('/get_review_period_stats', methods=['GET'])
def get_review_period_stats():
    start_date = request.args.get('start_date')
    end_date = request.args.get('end_date')

    conn = get_db_connection()
    ordered, reviewed, percent = review_stats(conn.cursor(), start_date, end_date)
    conn.close()
    colour, status_text = review_status(ordered, percent)

    return jsonify({
        'items_ordered_review_period': ordered,
        'items_reviewed_review_period': reviewed,
        'review_percentage': f'{percent:.2f}',
        'review_percentage_color': colour,
        'review_status': status_text,
    })


# Home page with form for adding a new order and displaying statistics
@app.route('/')
def index():
    conn = get_db_connection()
    cursor = conn.cursor()

    # Query to get the total number of orders
    cursor.execute('SELECT COUNT(*) FROM orders')
    total_orders = cursor.fetchone()[0]

    # Query to get the number of items ordered in the current year
    cursor.execute('''
        SELECT COUNT(*) FROM orders
        WHERE strftime('%Y', date_ordered) = strftime('%Y', 'now')
    ''')
    items_ordered_current_year = cursor.fetchone()[0]

    # Total value of items ordered
    cursor.execute('SELECT SUM(price) FROM orders')
    total_value = cursor.fetchone()[0] or 0
    total_value = f"{total_value:.2f}"  # Format the number to 2 decimal places as a string

    # Value of items ordered this year
    cursor.execute('''
        SELECT SUM(price) FROM orders
        WHERE strftime('%Y', date_ordered) = strftime('%Y', 'now')
    ''')
    current_year_value = cursor.fetchone()[0] or 0
    current_year_value = f"{current_year_value:.2f}"  # Format the number to 2 decimal places as a string

    # --- Sales statistics ---
    cursor.execute('''
        SELECT COUNT(*), SUM(sale_price), SUM(COALESCE(sale_fees, 0))
        FROM orders WHERE date_sold IS NOT NULL
    ''')
    row = cursor.fetchone()
    items_sold = row[0] or 0
    total_sales = row[1] or 0
    total_fees = row[2] or 0
    net_sales = total_sales - total_fees

    # Sales in the current year
    cursor.execute('''
        SELECT SUM(sale_price) FROM orders
        WHERE date_sold IS NOT NULL
        AND strftime('%Y', date_sold) = strftime('%Y', 'now')
    ''')
    sales_current_year = cursor.fetchone()[0] or 0

    # --- Review reminders and deliveries ---
    reviews_overdue, reviews_due_soon, awaiting_delivery = review_reminder_counts(cursor)

    # --- Evaluation period ---
    period_start, period_end, period_rolling = evaluation_window()
    if period_start and period_end:
        items_ordered_review_period, items_reviewed_review_period, review_percentage = \
            review_stats(cursor, period_start, period_end)
    else:
        items_ordered_review_period = items_reviewed_review_period = 0
        review_percentage = 0.0
    review_percentage_color, review_status_text = review_status(items_ordered_review_period, review_percentage)

    # The last 90 days, which Amazon's account warnings look at
    today = vine_today()
    recent_ordered, recent_reviewed, recent_percent = review_stats(
        cursor, (today - timedelta(days=RECENT_PERIOD_DAYS - 1)).isoformat(), today.isoformat())
    if recent_ordered == 0:
        recent_colour = 'inherit'
    else:
        recent_colour = 'green' if recent_percent >= minimum_review_percent() else 'red'

    conn.close()

    # Values passed in the address bar by the browser button, used to
    # pre-fill the 'Add a New Order' form
    prefill_url, _ = normalise_amazon_url(request.args.get('url', ''))
    sent_image = request.args.get('image', '').strip()
    if sent_image and not thumbnail_url(sent_image):
        # Logged so that if Amazon changes its picture addresses again, the log
        # shows exactly what was sent
        logging.warning(f"Browser button sent a picture address that wasn't recognised: {sent_image}")
    prefill_price = parse_price(request.args.get('price', ''))
    prefill = {
        'url': prefill_url if request.args.get('url') else '',
        'description': ' '.join(request.args.get('description', '').split()),
        'price': f'{prefill_price:.2f}' if prefill_price else '',
        'image_url': thumbnail_url(request.args.get('image', '')) or '',
        # True if the details came from an old copy of the browser button
        'old_button': bool(request.args.get('url')) and request.args.get('v') != BOOKMARKLET_VERSION,
    }

    # Return the values to the template
    return render_template('index.html',
                           prefill=prefill,
                           reviews_overdue=reviews_overdue,
                           reviews_due_soon=reviews_due_soon,
                           due_soon_days=DUE_SOON_DAYS,
                           bookmarklet=build_bookmarklet(request.host_url),
                           total_orders=total_orders,
                           items_ordered_current_year=items_ordered_current_year,
                           total_value=total_value,
                           current_year_value=current_year_value,
                           items_sold=items_sold,
                           total_sales=f"{total_sales:.2f}",
                           net_sales=f"{net_sales:.2f}",
                           sales_current_year=f"{sales_current_year:.2f}",
                           awaiting_delivery=awaiting_delivery,
                           period_rolling=period_rolling,
                           rolling_days=ROLLING_PERIOD_DAYS,
                           review_start=datetimeformat(period_start) or "Not set",
                           review_end=datetimeformat(period_end) or "Not set",
                           items_ordered_review_period=items_ordered_review_period,
                           items_reviewed_review_period=items_reviewed_review_period,
                           review_percentage=f"{review_percentage:.2f}%",
                           review_percentage_color=review_percentage_color,
                           review_status_text=review_status_text,
                           recent_days=RECENT_PERIOD_DAYS,
                           recent_ordered=recent_ordered,
                           recent_reviewed=recent_reviewed,
                           recent_percentage=f"{recent_percent:.2f}%",
                           recent_colour=recent_colour,
                           minimum_percent=minimum_review_percent(),
                           new_rules_start=f"{VINE_2027_RULES_START.day} {VINE_2027_RULES_START:%B %Y}")


# Add a new order
@app.route('/add', methods=['POST'])
def add_order():
    url, _ = normalise_amazon_url(request.form['url'])
    description = request.form['description'].strip()
    date_ordered = request.form['date_ordered']
    image_url = thumbnail_url(request.form.get('image_url', ''))

    # The price is optional - Vine items often have no price on Amazon yet.
    # A blank price is stored as NULL and shows as 'N/A' until you add it.
    price_text = request.form.get('price', '').strip()
    try:
        price = float(price_text) if price_text else None
    except ValueError:
        return "Error: The price must be a number (or left blank).", 400

    # Review due date is REVIEW_DUE_DAYS after the order date
    try:
        review_due_date = (datetime.strptime(date_ordered, '%Y-%m-%d')
                           + timedelta(days=REVIEW_DUE_DAYS)).strftime('%Y-%m-%d')
    except ValueError:
        return "Error: A valid order date is required.", 400
    review_date = None  # Initially, no review has been completed

    conn = get_db_connection()
    cursor = conn.cursor()
    cursor.execute('''
        INSERT INTO orders (url, description, price, date_ordered, review_due_date, review_date, image_url,
                            awaiting_delivery)
        VALUES (?, ?, ?, ?, ?, ?, ?, 1)
    ''', (url, description, price, date_ordered, review_due_date, review_date, image_url))
    conn.commit()
    conn.close()

    return redirect(url_for('index'))


# View all orders
@app.route('/orders')
def orders():
    conn = get_db_connection()
    cursor = conn.cursor()

    # Get the filter type, default to 'awaiting' if none (or an unknown one) is given
    filter_type = request.args.get('filter', 'awaiting')
    if filter_type not in dict(ORDER_FILTERS):
        filter_type = 'awaiting'

    # Pagination (applies to ALL filters)
    try:
        page = int(request.args.get('page', 1))
    except (TypeError, ValueError):
        page = 1
    if page < 1:
        page = 1
    per_page = 50

    # Server-side search (applies to ALL filters, so it works with pagination)
    q = request.args.get('q', '').strip()

    # Items become legally yours six months after the review date
    six_months_ago = (datetime.now() - timedelta(days=OWNERSHIP_DAYS)).strftime('%Y-%m-%d')

    search_sql = ''
    search_params = []
    if q:
        # Search across description, url and review text (review is helpful for reviewed items)
        search_sql = ' AND (description LIKE ? OR url LIKE ? OR review LIKE ?)'
        like = f'%{q}%'
        search_params = [like, like, like]

    def count_and_fetch(where_sql: str, params: list, order_by: str = 'date_ordered DESC'):
        nonlocal page

        # Total count for pagination controls
        cursor.execute(f'SELECT COUNT(*) FROM orders {where_sql}', params)
        row = cursor.fetchone()
        total = row[0] if row else 0

        # Clamp the requested page so a manual entry beyond the end
        # simply lands on the last page rather than showing nothing
        max_page = (total + per_page - 1) // per_page if total else 1
        if page > max_page:
            page = max_page
        offset = (page - 1) * per_page

        # Page of results
        cursor.execute(
            f'''
            SELECT id, description, price, date_ordered, review_date,
                   date_sold, sale_price, sale_platform, image_url,
                   date_delivered, awaiting_delivery
            FROM orders
            {where_sql}
            ORDER BY {order_by}
            LIMIT ? OFFSET ?
            ''',
            params + [per_page, offset]
        )
        return total, cursor.fetchall()

    if filter_type == 'reviewed':
        where_sql = 'WHERE review_date IS NOT NULL' + search_sql
        total_items, orders = count_and_fetch(where_sql, search_params)

    elif filter_type == 'awaiting':
        where_sql = 'WHERE review_date IS NULL' + search_sql
        total_items, orders = count_and_fetch(where_sql, search_params)

    elif filter_type == 'all':
        where_sql = 'WHERE 1=1' + search_sql
        total_items, orders = count_and_fetch(where_sql, search_params)

    elif filter_type == 'legally_mine':
        # Legally yours once the review is at least six months old
        where_sql = 'WHERE review_date <= ?' + search_sql
        total_items, orders = count_and_fetch(where_sql, [six_months_ago] + search_params)

    elif filter_type in ('overdue', 'due_soon'):
        # Not reviewed and past the due date, or due within the next few days -
        # most urgent first
        (overdue_sql, overdue_params), (due_soon_sql, due_soon_params) = review_due_conditions()
        condition, params = (overdue_sql, overdue_params) if filter_type == 'overdue' else (due_soon_sql, due_soon_params)
        where_sql = f'WHERE {condition}' + search_sql
        total_items, orders = count_and_fetch(where_sql, params + search_params,
                                              order_by=f'{DUE_DATE_SQL} ASC')

    elif filter_type == 'awaiting_delivery':
        # Still on their way - oldest orders first
        where_sql = 'WHERE awaiting_delivery = 1' + search_sql
        total_items, orders = count_and_fetch(where_sql, search_params, order_by='date_ordered ASC')

    elif filter_type == 'sold':
        # Sold items, most recent sale first
        where_sql = 'WHERE date_sold IS NOT NULL' + search_sql
        total_items, orders = count_and_fetch(where_sql, search_params, order_by='date_sold DESC')

    else:
        where_sql = 'WHERE review_date IS NULL' + search_sql
        total_items, orders = count_and_fetch(where_sql, search_params)

    total_pages = (total_items + per_page - 1) // per_page if total_items else 1

    # Tabs for the top of the page, with counts on the reminder and delivery tabs
    overdue_count, due_soon_count, awaiting_count = review_reminder_counts(cursor)
    badges = {'overdue': (overdue_count, 'overdue'), 'due_soon': (due_soon_count, 'due-soon'),
              'awaiting_delivery': (awaiting_count, 'delivery')}
    filter_tabs = [
        {'key': key, 'label': label,
         'badge': badges.get(key, (0, ''))[0], 'badge_kind': badges.get(key, (0, ''))[1]}
        for key, label in ORDER_FILTERS
    ]

    conn.close()

    # Format the dates to dd/mm/yyyy and prices to £x.xx before sending to the template
    formatted_orders = []
    for order in orders:
        if order['price'] is not None and order['price'] != '':
            formatted_price = f"£{float(order['price']):.2f}"  # Format the price to 2 decimal places with £ sign
        else:
            formatted_price = "N/A"  # Display N/A if price is missing or invalid

        if order['sale_price'] is not None:
            formatted_sale_price = f"£{float(order['sale_price']):.2f}"
        else:
            formatted_sale_price = "N/A"

        due_date, review_status = review_due_info(order['date_ordered'], order['review_date'],
                                                  order['date_delivered'])

        formatted_order = {
            'id': order['id'],
            'awaiting_delivery': bool(order['awaiting_delivery']),
            'review_due': due_date.strftime('%d/%m/%Y') if due_date else None,
            'review_status': review_status,
            'description': order['description'],
            'price': formatted_price,
            'date_ordered': datetime.strptime(order['date_ordered'], '%Y-%m-%d').strftime('%d/%m/%Y'),
            'review_date': order['review_date'],  # Include review_date for highlighting
            'date_sold': datetime.strptime(order['date_sold'], '%Y-%m-%d').strftime('%d/%m/%Y') if order['date_sold'] else None,
            'sale_price': formatted_sale_price,
            'sale_platform': order['sale_platform'] or '—',
            'image_url': order['image_url'],
        }
        formatted_orders.append(formatted_order)

    # Pass total_items and six_months_ago to the template
    return render_template(
        'orders.html',
        orders=formatted_orders,
        total_items=total_items,
        six_months_ago=six_months_ago,
        filter=filter_type,
        filter_tabs=filter_tabs,
        page=page,
        total_pages=total_pages,
        q=q
    )


@app.route('/orders/<int:order_id>', methods=['GET'])
def view_order(order_id):
    conn = get_db_connection()
    cursor = conn.cursor()

    # Fetch the order
    order = cursor.execute('SELECT * FROM orders WHERE id = ?', (order_id,)).fetchone()

    # Guard against an invalid order ID (e.g. typed into the address bar)
    if order is None:
        conn.close()
        return render_template('not_found.html'), 404

    # Fetch the distinct platforms already used, to feed the autocomplete datalist
    cursor.execute('''
        SELECT DISTINCT sale_platform FROM orders
        WHERE sale_platform IS NOT NULL AND trim(sale_platform) != ''
        ORDER BY sale_platform COLLATE NOCASE
    ''')
    platforms = [row['sale_platform'] for row in cursor.fetchall()]
    conn.close()

    # Convert the review from markdown to HTML, if it exists
    review_html = markdown.markdown(order['review']) if order['review'] else "No review yet"

    # Check if the user is editing the review (using a query parameter)
    is_editing = request.args.get('edit') == '1'

    # Ownership: items become legally yours six months after the review date
    if order['review_date']:
        review_date_obj = datetime.strptime(order['review_date'], '%Y-%m-%d')
        ownership_date_obj = review_date_obj + timedelta(days=OWNERSHIP_DAYS)
        ownership_date = ownership_date_obj.strftime('%d/%m/%Y')
        is_owned = ownership_date_obj <= datetime.now()
    else:
        ownership_date = None
        is_owned = False

    date_ordered = datetime.strptime(order['date_ordered'], '%Y-%m-%d')

    # Logic for review due date
    review_due_status = None
    if order['review']:  # If there's a review, set due date to 'Complete'
        review_due_date = 'Complete'
        review_date = datetime.strptime(order['review_date'], '%Y-%m-%d').strftime('%d/%m/%Y') if order['review_date'] else 'Not reviewed yet'
    else:
        # The review is due REVIEW_DUE_DAYS after the order date
        due_date, review_status = review_due_info(order['date_ordered'], order['review_date'],
                                                  order['date_delivered'])
        review_due_date = due_date.strftime('%d/%m/%Y') if due_date else 'Unknown'
        days_left = (due_date - datetime.now().date()).days if due_date else None
        if review_status == 'overdue':
            review_due_date += f" (overdue by {-days_left} day{'s' if days_left != -1 else ''})"
        elif review_status == 'due_soon':
            review_due_date += " (due today)" if days_left == 0 else f" (in {days_left} day{'s' if days_left != 1 else ''})"
        review_due_status = review_status
        review_date = 'Not reviewed yet'

    return render_template('view_order.html',
                           order=order,
                           review_html=review_html,
                           is_editing=is_editing,
                           datetime=datetime,
                           is_owned=is_owned,
                           ownership_date=ownership_date,
                           review_due_date=review_due_date,
                           review_due_status=review_due_status,
                           review_date=review_date,
                           platforms=platforms,
                           picture_message=request.args.get('picture_message'),
                           picture_error=request.args.get('picture_error'),
                           new_vine_rules=new_vine_rules(),
                           new_rules_start=f"{VINE_2027_RULES_START.day} {VINE_2027_RULES_START:%B %Y}",
                           today=vine_today().isoformat())


# Edit an order's description, URL and order date
@app.route('/orders/<int:order_id>/update_details', methods=['POST'])
def update_details(order_id):
    description = ' '.join(request.form.get('description', '').split())
    url, _ = normalise_amazon_url(request.form.get('url', ''))
    date_ordered = request.form.get('date_ordered', '').strip()

    if not description:
        return "Error: The description can't be empty.", 400
    try:
        order_date = datetime.strptime(date_ordered, '%Y-%m-%d')
    except ValueError:
        return "Error: A valid order date is required.", 400

    conn = get_db_connection()
    cursor = conn.cursor()
    order = cursor.execute('SELECT review_date FROM orders WHERE id = ?', (order_id,)).fetchone()
    if order is None:
        conn.close()
        return render_template('not_found.html'), 404

    # The order date can't be after the review was written
    if order['review_date'] and order_date > datetime.strptime(order['review_date'], '%Y-%m-%d'):
        conn.close()
        return "Error: The order date can't be later than the review date.", 400

    # Keep the stored due date in step with the order date (unless already reviewed)
    if order['review_date']:
        review_due_date = 'Complete'
    else:
        review_due_date = (order_date + timedelta(days=REVIEW_DUE_DAYS)).strftime('%Y-%m-%d')

    cursor.execute('''
        UPDATE orders
        SET description = ?, url = ?, date_ordered = ?, review_due_date = ?
        WHERE id = ?
    ''', (description, url, date_ordered, review_due_date, order_id))
    conn.commit()
    conn.close()

    return redirect(url_for('view_order', order_id=order_id))


def save_order_image(order_id, image_url):
    """Store a picture address against an order.  Returns False if there's no such order."""
    conn = get_db_connection()
    cursor = conn.cursor()
    cursor.execute('UPDATE orders SET image_url = ?, image_checked = NULL WHERE id = ?', (image_url, order_id))
    conn.commit()
    updated = cursor.rowcount
    conn.close()
    return bool(updated)


# Add (or replace) an order's picture from a pasted picture link (order page)
@app.route('/orders/<int:order_id>/set_image', methods=['POST'])
def set_image(order_id):
    image_url = thumbnail_url(request.form.get('image_url', ''))
    if not image_url:
        return redirect(url_for('view_order', order_id=order_id, picture_error=(
            "That doesn't look like an Amazon product picture link. On the Amazon page, right-click "
            "the main product picture and choose 'Copy Image Link' (or 'Copy image address'), then paste it.")))
    if not save_order_image(order_id, image_url):
        return render_template('not_found.html'), 404
    return redirect(url_for('view_order', order_id=order_id, picture_message="Picture saved."))


# Try to get an order's picture from Amazon automatically (order page)
@app.route('/orders/<int:order_id>/fetch_image', methods=['POST'])
def fetch_image(order_id):
    conn = get_db_connection()
    order = conn.execute('SELECT url FROM orders WHERE id = ?', (order_id,)).fetchone()
    conn.close()
    if order is None:
        return render_template('not_found.html'), 404
    if not order['url']:
        return redirect(url_for('view_order', order_id=order_id,
                                picture_error="This order has no product URL to fetch the picture from."))

    result = scrape_price_and_description(order['url'])
    if result['image_url']:
        save_order_image(order_id, result['image_url'])
        return redirect(url_for('view_order', order_id=order_id, picture_message="Picture fetched from Amazon."))

    if result['status'] == 'not_found':
        reason = "Amazon says this product's page no longer exists."
    elif result['status'] == 'blocked':
        reason = "Amazon blocked the request (its 'are you a robot?' check) - try again in a few minutes."
    elif result['status'] == 'error':
        reason = "Amazon couldn't be reached - try again in a few minutes."
    else:
        reason = "The Amazon page didn't have a picture the app could recognise."
    return redirect(url_for('view_order', order_id=order_id, picture_error=(
        f"Couldn't get the picture automatically. {reason} Please paste the picture link instead.")))


# Remove the picture from an order (from the order page)
@app.route('/orders/<int:order_id>/remove_image', methods=['POST'])
def remove_image(order_id):
    conn = get_db_connection()
    conn.execute('UPDATE orders SET image_url = NULL WHERE id = ?', (order_id,))
    conn.commit()
    conn.close()
    return redirect(url_for('view_order', order_id=order_id))


# Mark an order as delivered (from the order page, or the Delivered button on
# the orders list, which sends ajax=1 and gets a JSON reply)
@app.route('/orders/<int:order_id>/delivered', methods=['POST'])
def mark_delivered(order_id):
    wants_json = request.form.get('ajax') == '1'

    def reply(error=None, status=200):
        if wants_json:
            return jsonify({'success': error is None, 'error': error}), status
        if error:
            return f"Error: {error}", status
        return redirect(url_for('view_order', order_id=order_id))

    date_delivered = request.form.get('date_delivered', '').strip() or vine_today().isoformat()
    try:
        delivered = datetime.strptime(date_delivered, '%Y-%m-%d').date()
    except ValueError:
        return reply("A valid delivery date is required.", 400)
    if delivered > vine_today():
        return reply("The delivery date can't be in the future.", 400)

    conn = get_db_connection()
    order = conn.execute('SELECT date_ordered FROM orders WHERE id = ?', (order_id,)).fetchone()
    if order is None:
        conn.close()
        return reply("Order not found.", 404)
    if order['date_ordered'] and date_delivered < order['date_ordered']:
        conn.close()
        return reply("The delivery date can't be before the order date.", 400)

    conn.execute('UPDATE orders SET date_delivered = ?, awaiting_delivery = 0 WHERE id = ?',
                 (date_delivered, order_id))
    conn.commit()
    conn.close()
    return reply()


# Undo 'Mark as Delivered' (the order goes back to awaiting delivery)
@app.route('/orders/<int:order_id>/not_delivered', methods=['POST'])
def mark_not_delivered(order_id):
    conn = get_db_connection()
    conn.execute('UPDATE orders SET date_delivered = NULL, awaiting_delivery = 1 WHERE id = ?', (order_id,))
    conn.commit()
    conn.close()
    return redirect(url_for('view_order', order_id=order_id))


# Mark an order as sold (or update the sale details)
@app.route('/orders/<int:order_id>/mark_sold', methods=['POST'])
def mark_sold(order_id):
    date_sold = request.form.get('date_sold', '').strip()
    sale_price = request.form.get('sale_price', '').strip()
    sale_platform = request.form.get('sale_platform', '').strip()
    sale_fees = request.form.get('sale_fees', '').strip()

    # Validate the date
    try:
        datetime.strptime(date_sold, '%Y-%m-%d')
    except (TypeError, ValueError):
        return "Error: A valid sale date is required.", 400

    # Validate the sale price
    try:
        sale_price = float(sale_price)
    except (TypeError, ValueError):
        return "Error: A valid sale price is required.", 400

    # Fees are optional
    if sale_fees:
        try:
            sale_fees = float(sale_fees)
        except (TypeError, ValueError):
            return "Error: Fees must be a number (or left blank).", 400
    else:
        sale_fees = None

    # Platform is optional free text; store NULL rather than an empty string
    sale_platform = sale_platform or None

    conn = get_db_connection()
    cursor = conn.cursor()
    cursor.execute('''
        UPDATE orders
        SET date_sold = ?, sale_price = ?, sale_platform = ?, sale_fees = ?
        WHERE id = ?
    ''', (date_sold, sale_price, sale_platform, sale_fees, order_id))
    conn.commit()
    conn.close()

    return redirect(url_for('view_order', order_id=order_id))


# Remove the sale details from an order (undo 'Mark as Sold')
@app.route('/orders/<int:order_id>/clear_sale', methods=['POST'])
def clear_sale(order_id):
    conn = get_db_connection()
    cursor = conn.cursor()
    cursor.execute('''
        UPDATE orders
        SET date_sold = NULL, sale_price = NULL, sale_platform = NULL, sale_fees = NULL
        WHERE id = ?
    ''', (order_id,))
    conn.commit()
    conn.close()

    return redirect(url_for('view_order', order_id=order_id))


# Update the review date for an order
@app.route('/orders/<int:order_id>/review_date', methods=['POST'])
def update_review_date(order_id):
    review_date = request.form['review_date']

    conn = get_db_connection()
    cursor = conn.cursor()

    # Fetch the order's date_ordered to validate against it
    cursor.execute('SELECT date_ordered FROM orders WHERE id = ?', (order_id,))
    order = cursor.fetchone()

    if order is None:
        conn.close()
        return "Error: Order not found.", 404

    order_date = datetime.strptime(order['date_ordered'], '%Y-%m-%d')

    if review_date:
        review_date_obj = datetime.strptime(review_date, '%Y-%m-%d')

        # Check that the review date is not earlier than the order date
        if review_date_obj < order_date:
            conn.close()
            return "Error: Review date cannot be earlier than the order date.", 400

        # Update review date and set review_due_date to 'Complete'
        cursor.execute('''
            UPDATE orders
            SET review_date = ?, review_due_date = 'Complete'
            WHERE id = ?
        ''', (review_date, order_id))
        conn.commit()
    conn.close()

    return redirect(url_for('view_order', order_id=order_id))


# Update the review for an order (inline update)
@app.route('/orders/<int:order_id>/update_review', methods=['POST'])
def update_review(order_id):
    try:
        new_review = request.form['review']

        conn = get_db_connection()
        cursor = conn.cursor()

        # Fetch existing review_date
        cursor.execute('SELECT review_date FROM orders WHERE id = ?', (order_id,))
        row = cursor.fetchone()

        if row and row['review_date']:
            review_date = row['review_date']   # Preserve existing date
        else:
            review_date = datetime.now().strftime('%Y-%m-%d')  # First review

        cursor.execute(
            '''
            UPDATE orders
            SET review = ?, review_date = ?, review_due_date = "Complete"
            WHERE id = ?
            ''',
            (new_review, review_date, order_id)
        )

        conn.commit()
        conn.close()

        updated_review_html = markdown.markdown(new_review)

        return jsonify({
            "success": True,
            "updated_review_html": updated_review_html,
            "review_date": review_date,
            "review_due_date": "Complete"
        })

    except Exception as e:
        return jsonify({"success": False, "error": str(e)})


# Update the price for an order
@app.route('/update_price/<int:order_id>', methods=['POST'])
def update_price(order_id):
    try:
        # Get the price from the form
        new_price = request.form.get('price')
        if new_price is None or not new_price.strip():
            raise ValueError("Price cannot be empty.")

        # Convert to float
        price = float(new_price)

        # Update the price in the database
        conn = get_db_connection()
        cursor = conn.cursor()
        cursor.execute('UPDATE orders SET price = ? WHERE id = ?', (price, order_id))
        conn.commit()
        conn.close()

        return jsonify({"success": True})
    except Exception as e:
        return jsonify({"success": False, "error": str(e)})


# Delete an order
@app.route('/orders/<int:order_id>/delete', methods=['POST'])
def delete_order(order_id):
    conn = get_db_connection()
    cursor = conn.cursor()
    cursor.execute('DELETE FROM orders WHERE id = ?', (order_id,))
    conn.commit()
    conn.close()

    return redirect(url_for('orders'))


# Route to import data from CSV (POST because it modifies the database)
@app.route('/import_csv', methods=['POST'])
def import_csv():
    try:
        with open('VineOrders.csv', newline='') as csvfile:
            reader = csv.DictReader(csvfile)
            conn = get_db_connection()
            cursor = conn.cursor()

            new_items_count = 0  # Counter for new items added

            for row in reader:
                url = row['url']
                date_ordered = row['date_ordered']
                description = row['description']
                cursor.execute('SELECT COUNT(1) FROM orders WHERE url = ?', (url,))
                exists = cursor.fetchone()[0]

                if not exists:
                    cursor.execute('INSERT INTO orders (url, description, date_ordered) VALUES (?, ?, ?)',
                                   (url, description, date_ordered))
                    new_items_count += 1

            conn.commit()
            conn.close()

        return jsonify({"message": f"CSV data imported successfully! {new_items_count} new items added."}), 200

    except FileNotFoundError:
        return jsonify({"message": "Error: VineOrders.csv file not found."}), 404

    except Exception as e:
        return jsonify({"message": f"An error occurred: {str(e)}"}), 500


# Route to handle saving the review period
@app.route('/save_review_period', methods=['POST'])
def save_review_period():
    start_date = request.form['start_date']
    end_date = request.form['end_date']

    # Save to the database
    conn = get_db_connection()
    cursor = conn.cursor()

    # Insert the new review period into the table
    cursor.execute('''
        INSERT INTO review_periods (start_date, end_date)
        VALUES (?, ?)
    ''', (start_date, end_date))

    conn.commit()
    conn.close()

    return '', 204  # Return success without reloading the page


# Statistics page with charts and export links
@app.route('/stats')
def stats():
    conn = get_db_connection()
    cursor = conn.cursor()

    def month_series(rows, months=24):
        """Fill in any missing months with zero so the charts have no gaps."""
        data = {row[0]: row[1] for row in rows}
        labels = []
        values = []
        # Walk backwards from the current month
        current = datetime.now().replace(day=1)
        month_list = []
        for _ in range(months):
            month_list.append(current.strftime('%Y-%m'))
            # Step back one month
            current = (current - timedelta(days=1)).replace(day=1)
        for month in reversed(month_list):
            labels.append(datetime.strptime(month, '%Y-%m').strftime('%b %y'))
            values.append(data.get(month, 0))
        return labels, values

    # Orders per month (last 24 months)
    cursor.execute('''
        SELECT strftime('%Y-%m', date_ordered) AS month, COUNT(*)
        FROM orders
        WHERE date_ordered >= date('now', 'start of month', '-23 months')
        GROUP BY month
    ''')
    orders_month_labels, orders_month_values = month_series(cursor.fetchall())

    # Order value per year
    cursor.execute('''
        SELECT strftime('%Y', date_ordered) AS year,
               COUNT(*), ROUND(SUM(COALESCE(price, 0)), 2)
        FROM orders
        GROUP BY year
        ORDER BY year
    ''')
    year_rows = cursor.fetchall()
    year_labels = [row[0] for row in year_rows]
    year_counts = [row[1] for row in year_rows]
    year_values = [row[2] for row in year_rows]

    # Sales per month (last 24 months, gross)
    cursor.execute('''
        SELECT strftime('%Y-%m', date_sold) AS month,
               ROUND(SUM(sale_price), 2)
        FROM orders
        WHERE date_sold IS NOT NULL
        AND date_sold >= date('now', 'start of month', '-23 months')
        GROUP BY month
    ''')
    sales_month_labels, sales_month_values = month_series(cursor.fetchall())

    # Sales by platform (for the doughnut chart and the breakdown table)
    cursor.execute('''
        SELECT COALESCE(NULLIF(trim(sale_platform), ''), 'Not specified') AS platform,
               COUNT(*),
               ROUND(SUM(sale_price), 2),
               ROUND(SUM(COALESCE(sale_fees, 0)), 2)
        FROM orders
        WHERE date_sold IS NOT NULL
        GROUP BY platform
        ORDER BY SUM(sale_price) DESC
    ''')
    platform_rows = [
        {
            'platform': row[0],
            'items': row[1],
            'gross': row[2],
            'fees': row[3],
            'net': round(row[2] - row[3], 2),
        }
        for row in cursor.fetchall()
    ]

    # Headline totals for the top of the page
    cursor.execute('SELECT COUNT(*), ROUND(SUM(COALESCE(price, 0)), 2) FROM orders')
    total_orders, total_value = cursor.fetchone()
    cursor.execute('''
        SELECT COUNT(*), ROUND(COALESCE(SUM(sale_price), 0), 2),
               ROUND(COALESCE(SUM(COALESCE(sale_fees, 0)), 0), 2)
        FROM orders WHERE date_sold IS NOT NULL
    ''')
    items_sold, sales_gross, sales_fees = cursor.fetchone()

    conn.close()

    return render_template('stats.html',
                           total_orders=total_orders,
                           total_value=f"{(total_value or 0):.2f}",
                           items_sold=items_sold,
                           sales_gross=f"{sales_gross:.2f}",
                           sales_net=f"{(sales_gross - sales_fees):.2f}",
                           orders_month_labels=orders_month_labels,
                           orders_month_values=orders_month_values,
                           year_labels=year_labels,
                           year_counts=year_counts,
                           year_values=year_values,
                           sales_month_labels=sales_month_labels,
                           sales_month_values=sales_month_values,
                           platform_rows=platform_rows)


def csv_response(header, rows, filename):
    """Build a CSV download response from a header row and data rows."""
    output = io.StringIO()
    writer = csv.writer(output)
    writer.writerow(header)
    writer.writerows(rows)
    return Response(
        output.getvalue(),
        mimetype='text/csv',
        headers={'Content-Disposition': f'attachment; filename={filename}'}
    )


# Export every order as CSV
@app.route('/export/orders.csv')
def export_orders_csv():
    conn = get_db_connection()
    cursor = conn.cursor()
    cursor.execute('''
        SELECT description, url, price, date_ordered, date_delivered, review_date,
               date_sold, sale_platform, sale_price, sale_fees, image_url
        FROM orders
        ORDER BY date_ordered
    ''')
    rows = cursor.fetchall()
    conn.close()

    return csv_response(
        ['description', 'url', 'price', 'date_ordered', 'date_delivered', 'review_date',
         'date_sold', 'sale_platform', 'sale_price', 'sale_fees', 'image_url'],
        rows,
        'vine_orders.csv'
    )


# Export sold items as CSV (with net amounts, handy for tax records)
@app.route('/export/sales.csv')
def export_sales_csv():
    conn = get_db_connection()
    cursor = conn.cursor()
    cursor.execute('''
        SELECT description, date_ordered, price, date_sold,
               COALESCE(sale_platform, '') AS platform, sale_price,
               COALESCE(sale_fees, 0) AS fees,
               ROUND(sale_price - COALESCE(sale_fees, 0), 2) AS net
        FROM orders
        WHERE date_sold IS NOT NULL
        ORDER BY date_sold
    ''')
    rows = cursor.fetchall()
    conn.close()

    return csv_response(
        ['description', 'date_ordered', 'rrp', 'date_sold',
         'platform', 'sale_price', 'fees', 'net'],
        rows,
        'vine_sales.csv'
    )


# --- Picture catch-up ---
# Visits the Amazon page of each order that has no picture, one at a time and
# slowly, so pictures can be filled in for a large collection without having
# to open every order.  It runs in the background, so the browser can be closed.

# Seconds between Amazon requests.  This can be changed on the Settings page,
# within the limits below.  Each pause is a random time up to a third either
# side (e.g. 30 means 20-40 seconds), so requests don't arrive like clockwork.
DEFAULT_CATCHUP_INTERVAL = 30
CATCHUP_INTERVAL_LIMITS = (10, 600)
# If Amazon shows its bot-check page, wait this long before trying again,
# a little longer each time it happens in a row...
CATCHUP_BLOCK_WAIT = 10 * 60
# ...and give up after this many blocks in a row
CATCHUP_MAX_BLOCKS = 4
# How many recent results to show on the Settings page
CATCHUP_RECENT = 12

catchup_lock = threading.Lock()
catchup_stop = threading.Event()
catchup_skip = threading.Event()   # 'Skip this order' pressed during a robot pause
catchup_state = {
    'running': False,
    'checked': 0,        # Orders looked up in this run
    'found': 0,          # Pictures saved in this run
    'not_found': 0,      # Pages with no picture (or products removed)
    'blocked': 0,        # Times Amazon showed its bot-check page
    'total': 0,          # Orders queued at the start of this run
    'current': None,     # Description of the order being looked up
    'waiting_until': None,   # When the next look-up is due (a timestamp)
    'waiting_reason': '',
    'blocked_on': None,  # Description of the order Amazon blocked (during the pause)
    'blocked_on_id': None,
    'skipped': 0,        # Orders skipped with the Skip button
    'message': '',       # How the last run ended
    'recent': [],        # Most recent results, newest first
}


def catchup_interval():
    """The chosen number of seconds between look-ups, kept within the limits."""
    try:
        seconds = int(get_setting('catchup_interval', DEFAULT_CATCHUP_INTERVAL))
    except ValueError:
        seconds = DEFAULT_CATCHUP_INTERVAL
    return min(max(seconds, CATCHUP_INTERVAL_LIMITS[0]), CATCHUP_INTERVAL_LIMITS[1])


def save_catchup_interval(text):
    """Save the interval from the form.  Returns an error message, or None if all is well."""
    low, high = CATCHUP_INTERVAL_LIMITS
    try:
        seconds = int(str(text).strip())
    except ValueError:
        return f"The time between look-ups must be a whole number of seconds ({low} to {high})."
    if not low <= seconds <= high:
        return f"The time between look-ups must be between {low} and {high} seconds."
    set_setting('catchup_interval', seconds)
    return None


def catchup_update(**changes):
    with catchup_lock:
        catchup_state.update(changes)


def catchup_add_recent(order_id, description, outcome):
    with catchup_lock:
        catchup_state['recent'].insert(0, {'id': order_id, 'description': description, 'outcome': outcome})
        del catchup_state['recent'][CATCHUP_RECENT:]


def picture_counts():
    """How many orders have pictures, still need one, or had none found last time."""
    conn = get_db_connection()
    row = conn.execute("""
        SELECT
            SUM(CASE WHEN image_url IS NOT NULL AND image_url != '' THEN 1 ELSE 0 END),
            SUM(CASE WHEN (image_url IS NULL OR image_url = '') AND image_checked IS NULL
                      AND url IS NOT NULL AND url != '' THEN 1 ELSE 0 END),
            SUM(CASE WHEN (image_url IS NULL OR image_url = '') AND image_checked IS NOT NULL THEN 1 ELSE 0 END)
        FROM orders
    """).fetchone()
    conn.close()
    return {'with_picture': row[0] or 0, 'to_do': row[1] or 0, 'not_found_before': row[2] or 0}


def catchup_wait(seconds, reason):
    """
    Wait, unless Stop (or Skip) is pressed.  Returns 'stop', 'skip' or None
    if the wait simply finished.
    """
    catchup_update(waiting_until=time.time() + seconds, waiting_reason=reason)
    end = time.time() + seconds
    outcome = None
    # Check every second or so, so Stop and Skip respond quickly
    while True:
        if catchup_stop.is_set():
            outcome = 'stop'
            break
        if catchup_skip.is_set():
            outcome = 'skip'
            break
        remaining = end - time.time()
        if remaining <= 0:
            break
        catchup_stop.wait(min(1, remaining))
    catchup_skip.clear()
    catchup_update(waiting_until=None, waiting_reason='')
    return outcome


def picture_catchup(retry_not_found):
    """The background job: look up each order without a picture in turn."""
    conn = get_db_connection()
    sql = """
        SELECT id FROM orders
        WHERE (image_url IS NULL OR image_url = '') AND url IS NOT NULL AND url != ''
    """
    if not retry_not_found:
        sql += " AND image_checked IS NULL"
    # Newest orders first, as they're the ones you're most likely to look at
    order_ids = [row['id'] for row in conn.execute(sql + " ORDER BY date_ordered DESC, id DESC")]
    conn.close()

    catchup_update(total=len(order_ids))
    logging.info(f"Picture catch-up started: {len(order_ids)} orders to look up")
    blocks_in_a_row = 0
    message = "Finished - every order has been looked up."
    index = 0

    try:
        while index < len(order_ids):
            if catchup_stop.is_set():
                message = "Stopped. Press Start to carry on from where it got to."
                break

            conn = get_db_connection()
            order = conn.execute('SELECT id, description, url, image_url FROM orders WHERE id = ?',
                                 (order_ids[index],)).fetchone()
            conn.close()
            # Skip orders deleted, or given a picture another way, since the run began
            if order is None or order['image_url']:
                index += 1
                continue

            catchup_update(current=order['description'])
            result = scrape_price_and_description(order['url'])
            today = datetime.now().strftime('%Y-%m-%d')

            if result['status'] in ('blocked', 'error'):
                # Amazon said no (or couldn't be reached) - back off and try the same order again
                blocks_in_a_row += 1
                with catchup_lock:
                    catchup_state['blocked'] += 1
                if blocks_in_a_row >= CATCHUP_MAX_BLOCKS:
                    message = ("Stopped because Amazon kept blocking the requests. This usually passes - "
                               "press Start again in a few hours to carry on.")
                    break
                wait = CATCHUP_BLOCK_WAIT * blocks_in_a_row
                what = "showed its 'are you a robot?' page" if result['status'] == 'blocked' else "couldn't be reached"
                catchup_add_recent(order['id'], order['description'],
                                   f"Amazon {what} - pausing for {round(wait / 60)} minutes")
                catchup_update(current=None, blocked_on=order['description'], blocked_on_id=order['id'])
                outcome = catchup_wait(wait, f"Amazon {what}, so pausing before trying again")
                catchup_update(blocked_on=None, blocked_on_id=None)
                if outcome == 'stop':
                    message = "Stopped. Press Start to carry on from where it got to."
                    break
                if outcome == 'skip':
                    # Move on, and remember the order like one with no picture, so
                    # it isn't looked up again (unless 'retry' is ticked)
                    conn = get_db_connection()
                    conn.execute('UPDATE orders SET image_checked = ? WHERE id = ?', (today, order['id']))
                    conn.commit()
                    conn.close()
                    with catchup_lock:
                        catchup_state['skipped'] += 1
                    catchup_add_recent(order['id'], order['description'], 'Skipped')
                    blocks_in_a_row = 0
                    index += 1
                    if index < len(order_ids):
                        interval = catchup_interval()
                        if catchup_wait(random.uniform(interval * 2 / 3, interval * 4 / 3),
                                        "Pausing between orders") == 'stop':
                            message = "Stopped. Press Start to carry on from where it got to."
                            break
                continue

            blocks_in_a_row = 0
            conn = get_db_connection()
            if result['image_url']:
                conn.execute('UPDATE orders SET image_url = ?, image_checked = NULL WHERE id = ?',
                             (result['image_url'], order['id']))
                outcome = 'Picture saved'
                key = 'found'
            else:
                # Remember there's no picture, so it isn't looked up again next time
                conn.execute('UPDATE orders SET image_checked = ? WHERE id = ?', (today, order['id']))
                outcome = ('Product no longer on Amazon' if result['status'] == 'not_found'
                           else 'No picture on the Amazon page')
                key = 'not_found'
            conn.commit()
            conn.close()

            with catchup_lock:
                catchup_state['checked'] += 1
                catchup_state[key] += 1
            catchup_add_recent(order['id'], order['description'], outcome)
            index += 1

            # Pause before the next one (not needed after the last)
            if index < len(order_ids):
                catchup_update(current=None)
                # Read the interval each time, so a change on the Settings page applies straight away
                interval = catchup_interval()
                if catchup_wait(random.uniform(interval * 2 / 3, interval * 4 / 3),
                                "Pausing between orders") == 'stop':
                    message = "Stopped. Press Start to carry on from where it got to."
                    break
    except Exception as e:
        logging.exception("Picture catch-up failed")
        message = f"Stopped because of an error: {e}"
    finally:
        catchup_update(running=False, current=None, waiting_until=None, waiting_reason='',
                       blocked_on=None, blocked_on_id=None, message=message)
        logging.info(f"Picture catch-up ended: {message}")


@app.route('/pictures/catchup/start', methods=['POST'])
def start_picture_catchup():
    retry_not_found = request.form.get('retry_not_found') == 'on'
    error = save_catchup_interval(request.form.get('interval', DEFAULT_CATCHUP_INTERVAL))
    if error:
        return jsonify({'success': False, 'error': error})
    with catchup_lock:
        if catchup_state['running']:
            return jsonify({'success': False, 'error': 'The catch-up is already running.'})
        catchup_state.update(running=True, checked=0, found=0, not_found=0, blocked=0, total=0, skipped=0,
                             current=None, waiting_until=None, waiting_reason='', message='', recent=[],
                             blocked_on=None, blocked_on_id=None)
    catchup_stop.clear()
    catchup_skip.clear()
    threading.Thread(target=picture_catchup, args=(retry_not_found,), daemon=True,
                     name='picture-catchup').start()
    return jsonify({'success': True})


# Change the interval (from the Settings page, including while a catch-up is running)
@app.route('/pictures/catchup/interval', methods=['POST'])
def set_catchup_interval():
    error = save_catchup_interval(request.form.get('interval', ''))
    if error:
        return jsonify({'success': False, 'error': error, 'interval': catchup_interval()})
    return jsonify({'success': True, 'interval': catchup_interval()})


# Skip the order Amazon is blocking (only does anything during a robot pause)
@app.route('/pictures/catchup/skip', methods=['POST'])
def skip_picture_catchup():
    with catchup_lock:
        waiting_on_block = catchup_state['running'] and catchup_state['blocked_on_id'] is not None
    if waiting_on_block:
        catchup_skip.set()
    return jsonify({'success': waiting_on_block})


@app.route('/pictures/catchup/stop', methods=['POST'])
def stop_picture_catchup():
    catchup_stop.set()
    return jsonify({'success': True})


@app.route('/pictures/catchup/status')
def picture_catchup_status():
    with catchup_lock:
        state = dict(catchup_state)
        state['recent'] = list(catchup_state['recent'])
    if state['waiting_until']:
        state['seconds_to_wait'] = max(0, round(state['waiting_until'] - time.time()))
    else:
        state['seconds_to_wait'] = None
    del state['waiting_until']
    state['counts'] = picture_counts()
    state['average_delay'] = catchup_interval()
    return jsonify(state)


def folder_storage_warning(folder):
    """
    When running in Docker, check whether a folder is inside a folder mapped
    from the server (a Docker 'Path').  If it isn't, anything saved there only
    exists inside the container and is lost when the container is rebuilt.
    Returns a warning message, or None if all is well (or not in Docker).
    """
    if not os.path.exists('/.dockerenv'):
        return None
    try:
        with open('/proc/self/mountinfo') as f:
            # The 5th item on each line is where something is mounted.  Spaces
            # in folder names are written as \040, so turn them back.
            mount_points = [line.split()[4].replace('\\040', ' ') for line in f if line.strip()]
    except OSError:
        return None

    folder = os.path.abspath(folder)
    # Find the most specific mounted folder that contains this folder
    best = '/'
    for mount_point in mount_points:
        if (folder == mount_point or folder.startswith(mount_point.rstrip('/') + '/')) \
                and len(mount_point) > len(best):
            best = mount_point
    if best == '/':
        return (f"Warning: {folder} isn't in a folder mapped from your server, so backups saved there "
                f"would be lost when the container is rebuilt. Check the Docker Path's container path "
                f"matches the start of the backup folder.")
    return None


# Settings page (currently the backup options)
@app.route('/settings', methods=['GET', 'POST'])
def settings():
    message = None
    error = None

    if request.method == 'POST':
        # Both 'Save Settings' and 'Back Up Now' save what's in the form first,
        # so a backup always goes to the folder you can see on the page
        backup_now = request.form.get('action') == 'backup_now'
        enabled = request.form.get('backup_enabled') == 'on'
        folder = request.form.get('backup_dir', '').strip() or DEFAULT_BACKUP_DIR
        keep_text = request.form.get('backup_keep', '').strip()

        try:
            keep = int(keep_text)
            if keep < 1:
                raise ValueError
        except ValueError:
            error = "The number of backups to keep must be a whole number of at least 1."

        # Check the folder can be used if a backup is going to be made
        if not error and (enabled or backup_now):
            error = check_backup_folder(os.path.abspath(folder))

        if not error:
            set_setting('backup_enabled', '1' if enabled else '0')
            set_setting('backup_dir', folder)
            set_setting('backup_keep', keep)
            message = "Settings saved."
            if enabled or backup_now:
                try:
                    name = backup_database(force=backup_now)
                    full_path = os.path.join(os.path.abspath(folder), name)
                    if backup_now:
                        message = f"Settings saved, and a backup was made: {full_path}"
                    else:
                        message = f"Settings saved, and today's backup is in place: {full_path}"
                except Exception as e:
                    error = f"Settings saved, but the backup failed: {e}"

    enabled, folder, keep = backup_settings()
    backups = []
    for name in list_backups(folder):
        path = os.path.join(folder, name)
        backups.append({
            'name': name,
            'date': datetime.strptime(name[len('vine_orders-'):-len('.db')], '%Y-%m-%d').strftime('%d/%m/%Y'),
            'size': f"{os.path.getsize(path) / 1024:.0f} KB",
        })

    return render_template('settings.html',
                           picture_counts=picture_counts(),
                           catchup_interval=catchup_interval(),
                           catchup_limits=CATCHUP_INTERVAL_LIMITS,
                           message=message,
                           error=error,
                           warning=folder_storage_warning(folder),
                           backup_enabled=enabled,
                           backup_dir=get_setting('backup_dir', DEFAULT_BACKUP_DIR),
                           backup_dir_full=folder,
                           backup_keep=keep,
                           backups=backups)


# Download a copy of the whole database (a manual backup)
@app.route('/export/database')
def export_database():
    # Make a consistent copy first, rather than sending the live file
    temp_path = os.path.abspath('vine_orders-download.db')
    copy_database(temp_path)
    with open(temp_path, 'rb') as f:
        data = f.read()
    os.remove(temp_path)

    filename = f"vine_orders-{datetime.now().strftime('%Y-%m-%d')}.db"
    return Response(data, mimetype='application/octet-stream',
                    headers={'Content-Disposition': f'attachment; filename={filename}'})


if __name__ == '__main__':
    app.run(host='0.0.0.0', port=5000)
