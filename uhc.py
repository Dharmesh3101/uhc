import time
import random
import pyotp
import json
import csv
import os
from datetime import datetime
from pathlib import Path
from selenium import webdriver
from selenium.webdriver.common.by import By
from selenium.webdriver.chrome.options import Options
from selenium.webdriver.support.ui import WebDriverWait
from selenium.webdriver.support import expected_conditions as EC


PAYER_NAME_MAP = {
    "UNITED HEALTHCARE": "UHC",
    "UHC": "UHC",
    "UHC MEDICARE ADVANTAGE": "UHC MA",
    "UNITEDHEALTHCARE": "UHC",
    "UNITED HEALTH CARE": "UHC",
    "UHC COMMUNITY PLAN": "UHC CP",
    "UHCCOMMUNITYPLAN": "UHC CP",
}


def load_config(config_path="config.json"):
    try:
        with open(config_path, 'r', encoding='utf-8') as f:
            config = json.load(f)
        print(f"Config loaded successfully from: {config_path}")
        return config
    except FileNotFoundError:
        print(f"Config file not found: {config_path}")
        print("Creating default config file...")
        default_config = {
            "username": "",
            "password": "",
            "totp_seed": "",
            "url": "https://identity.onehealthcareid.com/oneapp/index.html#/login",
            "csv_file": "patients.csv",
            "download_dir": "",
            "npi_map": {}
        }
        with open(config_path, 'w', encoding='utf-8') as f:
            json.dump(default_config, f, indent=4)
        print(f"Default config created at: {config_path}")
        print("Please fill in the config file and restart the program.")
        raise
    except json.JSONDecodeError as e:
        print(f"Error reading config file: {str(e)}")
        raise


def human_like_typing(element, text):
    for char in text:
        element.send_keys(char)
        time.sleep(random.uniform(0.03, 0.10))


def get_totp_code(seed):
    totp = pyotp.TOTP(seed)
    return totp.now()


def read_patients_csv(filepath):
    patients = []
    with open(filepath, newline='', encoding='utf-8') as csvfile:
        reader = csv.DictReader(csvfile)
        for row in reader:
            patients.append(row)
    print(f"Total patients loaded: {len(patients)}")
    return patients


def convert_to_mmddyy(date_str):
    if not date_str or not date_str.strip():
        return "000000"
    s = date_str.strip()
    formats_to_try = [
        "%Y-%m-%d", "%Y/%m/%d", "%m-%d-%Y", "%m/%d/%Y",
        "%d-%m-%Y", "%d/%m/%Y", "%Y%m%d",
    ]
    for fmt in formats_to_try:
        try:
            dt = datetime.strptime(s, fmt)
            return dt.strftime("%m%d%y")
        except ValueError:
            continue
    digits = ''.join(filter(str.isdigit, s))
    if len(digits) >= 6:
        return digits[:6]
    return "000000"


def filter_payer_name(payer_name):
    if not payer_name:
        return "UNKNOWN"
    payer_upper = payer_name.strip().upper()
    for original, filtered in PAYER_NAME_MAP.items():
        if payer_upper == original.upper():
            return filtered
    for original, filtered in PAYER_NAME_MAP.items():
        if original.upper() in payer_upper or payer_upper in original.upper():
            return filtered
    return payer_name.strip()


def build_pdf_filename(row, status):
    pat_l_name = row.get("pat_l_name", "").strip() or "Unknown"
    pat_f_name = row.get("pat_f_name", "").strip() or "Unknown"

    invalid_chars = ['\\', '/', ':', '*', '?', '"', '<', '>', '|']
    for char in invalid_chars:
        pat_l_name = pat_l_name.replace(char, "")
        pat_f_name = pat_f_name.replace(char, "")

    raw_payer_name = row.get("payer_name", "UNKNOWN").strip()
    payer_name = filter_payer_name(raw_payer_name)

    date_raw = row.get("date", "").strip()
    date_mmddyy = convert_to_mmddyy(date_raw)

    if status.upper() == "ACTIVE":
        filename = f"{pat_l_name}, {pat_f_name} {payer_name} {date_mmddyy}.pdf"
    else:
        filename = f"{pat_l_name}, {pat_f_name} {payer_name} {status.upper()} {date_mmddyy}.pdf"

    return filename


def get_latest_pdf(download_dir, timeout=60):
    """
    Wait for a PDF to finish downloading.
    Prioritizes files matching 'Eligibility' in the name (the known download name),
    then falls back to the most recently modified PDF.
    """
    print("Waiting for PDF to download...")
    end_time = time.time() + timeout
    while time.time() < end_time:
        files = os.listdir(download_dir)
        # Check no partial downloads are in progress
        crdownload_files = [f for f in files if f.endswith('.crdownload') or f.endswith('.tmp')]
        pdf_files = [f for f in files if f.endswith('.pdf')]

        if pdf_files and not crdownload_files:
            # First priority: match the known filename pattern from the site
            eligibility_pdfs = [
                f for f in pdf_files
                if 'eligibility' in f.lower() or 'secure provider portal' in f.lower()
            ]
            if eligibility_pdfs:
                # Pick the most recently modified among matching files
                eligibility_pdfs.sort(
                    key=lambda x: os.path.getmtime(os.path.join(download_dir, x)),
                    reverse=True
                )
                found = os.path.join(download_dir, eligibility_pdfs[0])
                print(f"Found eligibility PDF: {eligibility_pdfs[0]}")
                return found

            # Fallback: most recently modified PDF
            pdf_files.sort(
                key=lambda x: os.path.getmtime(os.path.join(download_dir, x)),
                reverse=True
            )
            return os.path.join(download_dir, pdf_files[0])

        time.sleep(1)
    return None


def dismiss_ma_referral_popup(driver):
    """
    Clicks the 'Do not show again' link for the maReferralPopup if it is visible.
    This popup can appear after clicking print/download.
    """
    try:
        dont_show_link = driver.find_elements(By.ID, "maReferralPopupDontshow")
        if dont_show_link and dont_show_link[0].is_displayed():
            print("maReferralPopup 'Do not show again' link detected — clicking it.")
            driver.execute_script("arguments[0].click();", dont_show_link[0])
            time.sleep(1.5)
            return True
    except Exception:
        pass
    return False


def close_all_popups(driver, max_attempts=3, wait_between_attempts=1.5):
    for attempt in range(max_attempts):
        if attempt > 0:
            time.sleep(wait_between_attempts)

        closed_any = False

        # --- NEW: dismiss maReferralPopup if present ---
        try:
            if dismiss_ma_referral_popup(driver):
                closed_any = True
        except Exception:
            pass

        try:
            eligibility_close = driver.find_elements(By.ID, "eligibility_verification_close_icon")
            if eligibility_close and eligibility_close[0].is_displayed():
                driver.execute_script("arguments[0].click();", eligibility_close[0])
                time.sleep(1)
                closed_any = True
        except Exception:
            pass

        try:
            modal_close = driver.find_elements(By.ID, "modal-close-button")
            if modal_close and modal_close[0].is_displayed():
                driver.execute_script("arguments[0].click();", modal_close[0])
                time.sleep(1)
                closed_any = True
        except Exception:
            pass

        try:
            chat_close = driver.find_elements(
                By.CSS_SELECTOR,
                "button.abyss-modal-close-button[aria-label='Close']"
            )
            if chat_close and chat_close[0].is_displayed():
                driver.execute_script("arguments[0].click();", chat_close[0])
                time.sleep(1)
                closed_any = True
        except Exception:
            pass

        try:
            generic_close = driver.find_elements(
                By.XPATH,
                "//button[contains(@onclick,'eligibility_popup_closePopup')]"
            )
            if generic_close and generic_close[0].is_displayed():
                driver.execute_script("arguments[0].click();", generic_close[0])
                time.sleep(1)
                closed_any = True
        except Exception:
            pass

        try:
            dont_show_btns = driver.find_elements(
                By.XPATH,
                "//button[contains(translate(normalize-space(.),'ABCDEFGHIJKLMNOPQRSTUVWXYZ','abcdefghijklmnopqrstuvwxyz'),'don') and contains(translate(normalize-space(.),'ABCDEFGHIJKLMNOPQRSTUVWXYZ','abcdefghijklmnopqrstuvwxyz'),'show')]"
            )
            for btn in dont_show_btns:
                if btn.is_displayed():
                    driver.execute_script("arguments[0].click();", btn)
                    time.sleep(1)
                    closed_any = True
        except Exception:
            pass

        try:
            overlay_close = driver.find_elements(
                By.XPATH,
                "//button[@aria-label='Close' or @aria-label='close' or @title='Close' or @title='close']"
            )
            for btn in overlay_close:
                try:
                    if btn.is_displayed():
                        driver.execute_script("arguments[0].click();", btn)
                        time.sleep(1)
                        closed_any = True
                        break
                except Exception:
                    pass
        except Exception:
            pass

        if not closed_any:
            break


def get_patient_status(driver):
    try:
        policy_box = WebDriverWait(driver, 10).until(
            EC.presence_of_element_located((By.CSS_SELECTOR, "div[data-testid='policy-box']"))
        )

        status_elements = policy_box.find_elements(By.CSS_SELECTOR, "span.abyss-c-kHeJxy")

        for elem in status_elements:
            text = elem.text.strip()
            if text and text.lower() in ['active', 'inactive', 'pending', 'terminated', 'suspended']:
                return text

        return "Active"
    except Exception:
        return "Active"


# ═══════════════════════════════════════════════════════════════
# NEW FUNCTIONS FOR AUTH.CSV FEATURE
# ═══════════════════════════════════════════════════════════════

def wait_for_plan_type(driver, timeout=30):
    """
    Waits until the plan type element is present, visible, and has text.
    Returns True if found, False if timeout.
    """
    print("Waiting for plan type to load...")
    try:
        # Wait for the plan-type div to be present
        plan_type_div = WebDriverWait(driver, timeout).until(
            EC.presence_of_element_located((By.CSS_SELECTOR, "div[data-testid='plan-type']"))
        )
        
        # Wait for the span inside to be visible and have text
        plan_type_span = WebDriverWait(driver, timeout).until(
            EC.visibility_of_element_located((By.CSS_SELECTOR, "div[data-testid='plan-type'] span.abyss-c-cQFdVt"))
        )
        
        # Additional check: ensure the span has non-empty text
        WebDriverWait(driver, timeout).until(
            lambda d: len(plan_type_span.text.strip()) > 0
        )
        
        print(f"Plan type element found and loaded: {plan_type_span.text.strip()}")
        return True
        
    except Exception as e:
        print(f"Plan type element not found within {timeout} seconds: {str(e)}")
        return False


def get_plan_type(driver):
    """
    Reads plan type from the webpage.
    Returns the full text from the span element inside data-testid='plan-type'
    Assumes wait_for_plan_type() has already been called successfully.
    """
    try:
        plan_type_div = driver.find_element(By.CSS_SELECTOR, "div[data-testid='plan-type']")
        plan_type_span = plan_type_div.find_element(By.CSS_SELECTOR, "span.abyss-c-cQFdVt")
        plan_type_text = plan_type_span.text.strip()
        print(f"Plan Type (full): {plan_type_text}")
        return plan_type_text
    except Exception as e:
        print(f"Error reading plan type: {str(e)}")
        return "Unknown"


def extract_plan_type_word(plan_type_text):
    """
    Extracts the first word from plan type.
    Example: "Medicare Primary" → "Medicare"
    """
    if not plan_type_text or plan_type_text == "Unknown":
        return "Unknown"
    
    first_word = plan_type_text.split()[0] if plan_type_text.split() else "Unknown"
    print(f"Plan Type (extracted): {first_word}")
    return first_word


def initialize_auth_csv(filepath="auth.csv"):
    """
    Creates a fresh auth.csv file with headers.
    Overwrites if file already exists.
    """
    with open(filepath, 'w', newline='', encoding='utf-8') as csvfile:
        fieldnames = ['pat_f_name', 'pat_l_name', 'dob', 'plan_type', 'npi', 'id']
        writer = csv.DictWriter(csvfile, fieldnames=fieldnames)
        writer.writeheader()
    print(f"Initialized fresh {filepath}")


def write_to_auth_csv(patient_data, filepath="auth.csv"):
    """
    Appends a patient record to auth.csv
    """
    with open(filepath, 'a', newline='', encoding='utf-8') as csvfile:
        fieldnames = ['pat_f_name', 'pat_l_name', 'dob', 'plan_type', 'npi', 'id']
        writer = csv.DictWriter(csvfile, fieldnames=fieldnames)
        writer.writerow(patient_data)
    print(f"Written to {filepath}: {patient_data['pat_f_name']} {patient_data['pat_l_name']}")


# ═══════════════════════════════════════════════════════════════
# END OF NEW FUNCTIONS
# ═══════════════════════════════════════════════════════════════


def click_eligibility_menu(driver):
    try:
        eligibility_link = WebDriverWait(driver, 15).until(
            EC.element_to_be_clickable((By.CSS_SELECTOR,
                "a[href='#/eligibility'] div[data-testid='eligibility-link']"
            ))
        )
        driver.execute_script("arguments[0].click();", eligibility_link)
        time.sleep(3)
        return
    except Exception:
        pass

    try:
        eligibility_link = WebDriverWait(driver, 10).until(
            EC.element_to_be_clickable((By.XPATH,
                "//a[@href='#/eligibility']//div[@data-testid='eligibility-link']"
            ))
        )
        driver.execute_script("arguments[0].click();", eligibility_link)
        time.sleep(3)
        return
    except Exception:
        pass


def clear_input_fields(driver):
    try:
        member_id_field = driver.find_element(By.ID, "eligibility-memberid-input")
        member_id_field.clear()
    except Exception:
        pass

    try:
        dob_field = driver.find_element(By.ID, "eligibility-dateofbirth-input")
        dob_field.clear()
    except Exception:
        pass


def process_eligibility(driver, patient, download_dir, npi_map):
    try:
        print(f"\nProcessing: {patient['pat_f_name']} {patient['pat_l_name']}")
        print(f"Member ID : {patient['member_id']}")
        print(f"DOB       : {patient['dob']}")
        print(f"Payer     : {patient['payer_name']}")

        close_all_popups(driver)
        click_eligibility_menu(driver)
        close_all_popups(driver)

        member_id_field = WebDriverWait(driver, 15).until(
            EC.element_to_be_clickable((By.ID, "eligibility-memberid-input"))
        )
        member_id_field.click()
        member_id_field.clear()
        time.sleep(0.5)
        human_like_typing(member_id_field, patient['member_id'])
        time.sleep(1)

        dob_field = WebDriverWait(driver, 15).until(
            EC.element_to_be_clickable((By.ID, "eligibility-dateofbirth-input"))
        )
        dob_field.click()
        dob_field.clear()
        time.sleep(0.5)
        human_like_typing(dob_field, patient['dob'])
        time.sleep(1)

        close_all_popups(driver)

        verify_btn = WebDriverWait(driver, 10).until(
            EC.element_to_be_clickable((By.ID, "submit-search-button"))
        )
        verify_btn.click()

        time.sleep(3)

        try:
            error_close_btn = WebDriverWait(driver, 5).until(
                EC.presence_of_element_located((By.CSS_SELECTOR, "button[data-testid='loading-close-button']"))
            )
            if error_close_btn.is_displayed():
                print(f"ERROR: Incorrect patient details for {patient['pat_f_name']} {patient['pat_l_name']}")
                driver.save_screenshot(f"error_incorrect_{patient['member_id']}.png")
                print(f"Screenshot saved: error_incorrect_{patient['member_id']}.png")
                driver.execute_script("arguments[0].click();", error_close_btn)
                time.sleep(2)
                clear_input_fields(driver)
                print(f"Skipping patient: {patient['pat_f_name']} {patient['pat_l_name']}")
                return
        except Exception:
            pass

        WebDriverWait(driver, 30).until(
            lambda d: d.execute_script("return document.readyState") == "complete"
        )
        time.sleep(5)

        close_all_popups(driver, max_attempts=4, wait_between_attempts=2)

        status = get_patient_status(driver)
        print(f"Status: {status}")

        # ═══════════════════════════════════════════════════════════════
        # UPDATED: WAIT FOR PLAN TYPE TO LOAD BEFORE PROCEEDING
        # ═══════════════════════════════════════════════════════════════
        
        # Wait until plan type element is fully loaded
        plan_type_loaded = wait_for_plan_type(driver, timeout=30)
        
        if not plan_type_loaded:
            print(f"ERROR: Plan type not found for {patient['pat_f_name']} {patient['pat_l_name']}")
            driver.save_screenshot(f"error_plantype_{patient['member_id']}.png")
            print(f"Skipping patient: {patient['pat_f_name']} {patient['pat_l_name']}")
            return
        
        # Now that plan type is confirmed loaded, read it
        plan_type_full = get_plan_type(driver)
        plan_type = extract_plan_type_word(plan_type_full)
        
        # Get NPI from patient CSV
        npi = patient.get('npi', '').strip()
        
        # Look up ID from npi_map
        provider_id = npi_map.get(npi, "")
        
        if not provider_id:
            print(f"WARNING: No ID found in npi_map for NPI: {npi}")
        
        # Prepare data for auth.csv
        auth_data = {
            'pat_f_name': patient.get('pat_f_name', '').strip(),
            'pat_l_name': patient.get('pat_l_name', '').strip(),
            'dob': patient.get('dob', '').strip(),
            'plan_type': plan_type,
            'npi': npi,
            'id': provider_id
        }
        
        # Write to auth.csv
        write_to_auth_csv(auth_data)
        
        # ═══════════════════════════════════════════════════════════════
        # ONLY AFTER PLAN TYPE IS LOADED AND SAVED - PROCEED WITH PRINT
        # ═══════════════════════════════════════════════════════════════

        print("Plan type confirmed - proceeding to print...")
        
        print_btn = WebDriverWait(driver, 20).until(
            EC.presence_of_element_located((By.ID, "print-button-action"))
        )
        driver.execute_script("arguments[0].scrollIntoView(true);", print_btn)
        time.sleep(2)

        close_all_popups(driver)

        print_btn = WebDriverWait(driver, 15).until(
            EC.element_to_be_clickable((By.ID, "print-button-action"))
        )
        driver.execute_script("arguments[0].click();", print_btn)
        time.sleep(3)

        # --- NEW: dismiss maReferralPopup if it appears after clicking print ---
        dismiss_ma_referral_popup(driver)

        save_pdf_button = WebDriverWait(driver, 30).until(
            EC.visibility_of_element_located(
                (By.CSS_SELECTOR, "button[data-testid='sde-print-page-abyss-button-root']")
            )
        )

        driver.execute_script("arguments[0].scrollIntoView(true);", save_pdf_button)
        time.sleep(0.5)
        driver.execute_script("arguments[0].click();", save_pdf_button)
        print("Print/Save as PDF button clicked.")

        # --- NEW: dismiss maReferralPopup if it appears after clicking save PDF ---
        time.sleep(1)
        dismiss_ma_referral_popup(driver)

        latest_pdf = get_latest_pdf(download_dir, timeout=60)

        if latest_pdf and os.path.exists(latest_pdf):
            pdf_filename = build_pdf_filename(patient, status)
            new_file_path = os.path.join(download_dir, pdf_filename)
            print(f"PDF Filename: {pdf_filename}")

            if os.path.exists(new_file_path):
                os.remove(new_file_path)

            os.rename(latest_pdf, new_file_path)
            print(f"PDF renamed and saved: {new_file_path}")
        else:
            print(f"ERROR: PDF download failed or timed out for {patient['pat_f_name']} {patient['pat_l_name']}")
            driver.save_screenshot(f"error_download_{patient['member_id']}.png")

        try:
            close_icon = WebDriverWait(driver, 10).until(
                EC.element_to_be_clickable((By.XPATH,
                    "//span[@title='close' and normalize-space(.)='close']"
                ))
            )
            driver.execute_script("arguments[0].click();", close_icon)
            time.sleep(2)
        except Exception:
            pass

        click_eligibility_menu(driver)
        close_all_popups(driver)
        time.sleep(2)

    except Exception as e:
        print(f"Error processing {patient['pat_f_name']} {patient['pat_l_name']}: {str(e)}")
        driver.save_screenshot(f"error_{patient['member_id']}.png")
        close_all_popups(driver)


def login_automation():
    config = load_config("config.json")

    USERNAME = config.get("username", "")
    PASSWORD = config.get("password", "")
    TOTP_SEED = config.get("totp_seed", "")
    URL = config.get("url", "https://identity.onehealthcareid.com/oneapp/index.html#/login")
    CSV_FILE = config.get("csv_file", "patients.csv")
    DOWNLOAD_DIR = config.get("download_dir", "").strip()
    NPI_MAP = config.get("npi_map", {})  # NEW: Load NPI map

    if not DOWNLOAD_DIR:
        DOWNLOAD_DIR = str(Path.home() / "Downloads")

    print(f"Username     : {USERNAME}")
    print(f"URL          : {URL}")
    print(f"CSV File     : {CSV_FILE}")
    print(f"Download Dir : {DOWNLOAD_DIR}")
    print(f"NPI Map      : {len(NPI_MAP)} entries loaded")

    # NEW: Initialize fresh auth.csv at the start
    initialize_auth_csv("auth.csv")

    print_settings = {
        "recentDestinations": [{
            "id": "Save as PDF",
            "origin": "local",
            "account": ""
        }],
        "selectedDestinationId": "Save as PDF",
        "version": 2,
        "isHeaderFooterEnabled": True,
        "isLandscapeEnabled": False,
        "isCssBackgroundEnabled": True,
        "scalingType": 3,
        "scaling": "100",
        "marginsType": 0,
        "mediaSize": {
            "height_microns": 279400,
            "imageable_area_bottom_microns": 0,
            "imageable_area_left_microns": 0,
            "imageable_area_right_microns": 215900,
            "imageable_area_top_microns": 279400,
            "name": "NA_LETTER",
            "width_microns": 215900,
            "custom_display_name": "Letter",
            "is_default": True
        }
    }

    chrome_options = Options()
    chrome_options.add_argument("--start-maximized")
    chrome_options.add_argument("--disable-extensions")
    chrome_options.add_argument("--disable-infobars")
    chrome_options.add_argument("--disable-notifications")
    chrome_options.add_argument("--disable-popup-blocking")
    chrome_options.add_argument("--no-sandbox")
    chrome_options.add_argument("--disable-dev-shm-usage")
    chrome_options.add_argument("--disable-blink-features=AutomationControlled")
    chrome_options.add_argument("--log-level=3")
    chrome_options.add_argument("--enable-cookies")
    chrome_options.add_argument("--disable-web-security")
    chrome_options.add_argument("--allow-running-insecure-content")
    chrome_options.add_argument("--kiosk-printing")

    chrome_options.add_experimental_option("excludeSwitches",
        ["enable-automation", "enable-logging"])
    chrome_options.add_experimental_option("useAutomationExtension", False)

    chrome_options.add_experimental_option("prefs", {
        "download.prompt_for_download": False,
        "download.directory_upgrade": True,
        "download.default_directory": DOWNLOAD_DIR,
        "plugins.always_open_pdf_externally": True,
        "savefile.default_directory": DOWNLOAD_DIR,
        "printing.print_preview_sticky_settings.appState": json.dumps(print_settings),
        "printing.default_destination_selection_rules": json.dumps({
            "kind": "local",
            "namePattern": "Save as PDF"
        }),
        "credentials_enable_service": False,
        "profile.password_manager_enabled": False,
        "profile.default_content_setting_values.cookies": 1,
        "profile.block_third_party_cookies": False,
        "autofill.profile_enabled": False,
    })

    print("Launching browser...")
    driver = webdriver.Chrome(options=chrome_options)

    driver.execute_script(
        "Object.defineProperty(navigator, 'webdriver', {get: () => undefined})"
    )
    driver.execute_cdp_cmd("Network.enable", {})
    driver.execute_cdp_cmd("Network.setExtraHTTPHeaders",
        {"headers": {
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                          "AppleWebKit/537.36 (KHTML, like Gecko) "
                          "Chrome/120.0.0.0 Safari/537.36"
        }})

    try:
        print("Opening website...")
        driver.get("https://secure.uhcprovider.com/")
        time.sleep(3)
        driver.get(URL)

        WebDriverWait(driver, 15).until(
            lambda d: d.execute_script("return document.readyState") == "complete"
        )
        print("Page loaded successfully.")
        time.sleep(2)

        print("Entering username...")
        username_field = WebDriverWait(driver, 15).until(
            EC.element_to_be_clickable((By.ID, "username"))
        )
        username_field.click()
        time.sleep(0.5)
        human_like_typing(username_field, USERNAME)
        time.sleep(1)

        print("Clicking Continue...")
        continue_btn = WebDriverWait(driver, 10).until(
            EC.element_to_be_clickable((By.ID, "btnLogin"))
        )
        continue_btn.click()
        time.sleep(3)

        print("Entering password...")
        password_field = WebDriverWait(driver, 15).until(
            EC.element_to_be_clickable((By.ID, "login-pwd"))
        )
        password_field.click()
        time.sleep(0.5)
        human_like_typing(password_field, PASSWORD)
        time.sleep(1)

        print("Clicking Continue...")
        login_btn = WebDriverWait(driver, 10).until(
            EC.element_to_be_clickable((By.ID, "btnLogin"))
        )
        login_btn.click()
        time.sleep(3)

        print("Clicking Via Microsoft Authenticator...")
        totp_button = WebDriverWait(driver, 15).until(
            EC.element_to_be_clickable((By.XPATH,
                "//button[@data-cy='data-totp-field' and @id='totp']"))
        )
        totp_button.click()
        time.sleep(3)

        print("Generating TOTP code...")
        otp_code = get_totp_code(TOTP_SEED)
        print(f"OTP Code Generated: {otp_code}")

        print("Entering OTP code...")
        totp_input = WebDriverWait(driver, 15).until(
            EC.element_to_be_clickable((By.XPATH,
                "//input[@data-cy='data-totp-field' and @id='totp']"))
        )
        totp_input.click()
        time.sleep(0.5)
        human_like_typing(totp_input, otp_code)
        time.sleep(1)

        print("Clicking Verify Continue...")
        verify_btn = WebDriverWait(driver, 10).until(
            EC.element_to_be_clickable((By.ID, "btnVerify"))
        )
        verify_btn.click()

        print("Login with MFA completed!")
        time.sleep(5)
        print("Current URL: " + driver.current_url)

        close_all_popups(driver, max_attempts=3, wait_between_attempts=2)

        print("\nReading patients from CSV...")
        patients = read_patients_csv(CSV_FILE)

        for index, patient in enumerate(patients):
            print(f"\n{'=' * 50}")
            print(f"Patient {index + 1} of {len(patients)}")
            print(f"{'=' * 50}")
            process_eligibility(driver, patient, DOWNLOAD_DIR, NPI_MAP)  # NEW: Pass NPI_MAP
            time.sleep(3)

        print("\nAll patients processed successfully!")
        print(f"\nauth.csv has been created with {len(patients)} patient records.")

    except Exception as e:
        print("Error: " + str(e))
        driver.save_screenshot("error.png")
        print("Screenshot saved.")

    finally:
        input("\nPress ENTER to close browser...")
        driver.quit()


if __name__ == "__main__":
    print("=" * 50)
    print("   LOGIN AUTOMATION STARTED")
    print("=" * 50)
    login_automation()