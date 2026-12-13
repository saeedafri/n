"""Resolve macro database settings without changing the host application's environment."""
import os
from pathlib import Path

from dotenv import dotenv_values
from .fred_credentials import resolve_api_key

DATABASE = 'coresight_market_data_stg'
ROOT = Path(__file__).resolve().parents[1]
PUBLIC_BASE_URL = 'https://marketdata-stg.coresight.com'


def load_runtime_environment(env_file=None):
    """Bootstrap the scheduled process; ordinary UI reads do not mutate globals."""
    from dotenv import load_dotenv
    if env_file:
        load_dotenv(env_file, override=False)
    load_dotenv(ROOT / '.env', override=False)
    if not os.environ.get('FRED_API_KEY', '').strip() and resolve_api_key():
        os.environ['FRED_API_KEY'] = resolve_api_key()
    cloud = bool(os.getenv('WEBSITE_INSTANCE_ID') or os.getenv('WEBSITE_SITE_NAME'))
    state = Path('/home/data/macros') if cloud else ROOT / '.cache' / 'macros'
    defaults = {
        'BLS_CONTACT_EMAIL': 'dataautomation@coresight.com',
        'MACRO_REPORT_BASE_URL': PUBLIC_BASE_URL,
        'MACRO_EMAIL_RECIPIENTS': 'mohdsaeedafri@coresight.com',
        'MACRO_EMAIL_HEARTBEAT': '1',
        'MACRO_EMAIL_STATE_DIR': str(state / 'email-state'),
        'MACROS_SCHEDULER_STATE_DIR': str(state / 'scheduler'),
        'ETL_LOG_DIR': str(Path('/home/LogFiles/macros') if cloud else ROOT / 'logs' / 'macros'),
    }
    for name, value in defaults.items():
        if not os.environ.get(name):
            os.environ[name] = value


def runtime_configuration_issues():
    missing = [name for name in ('EMAIL_PASSWORD',)
               if not os.environ.get(name, '').strip()]
    if not resolve_api_key():
        missing.append('FRED_API_KEY')
    try:
        connection_kwargs(readonly=False)
    except ValueError:
        missing.append('warehouse writer credentials (MACROS_ETL_DB_* or STG_DB_*)')
    return missing


def connection_kwargs(readonly=True):
    settings = {**dotenv_values(ROOT / '.env'), **os.environ}
    profile = settings.get('MACRO_DB_PROFILE', '').strip().upper()

    def setting(name, default=None):
        candidates = ([] if readonly else [f'MACROS_ETL_DB_{name}']) + [f'MACROS_DB_{name}']
        if profile:
            candidates.append(f'DB_{name}_{profile}')
        candidates += [f'STG_DB_{name}', f'DB_{name}']
        return next((settings[key] for key in candidates if settings.get(key) not in (None, '')), default)

    database = setting('NAME', DATABASE)
    if database != DATABASE:
        raise ValueError(f'macros requires database {DATABASE}')
    host, user, password = setting('HOST'), setting('USER'), setting('PASSWORD')
    if not host or not user or password is None:
        raise ValueError('Configure MACROS_DB_HOST/USER/PASSWORD or MIP STG_DB_* credentials')
    ssl_ca = settings.get('MACROS_DB_SSL_CA_PATH') or settings.get('DB_SSL_CA_PATH') or settings.get('SSL_CA')
    return {
        'host': host, 'user': user, 'password': password, 'database': DATABASE,
        'port': int(setting('PORT', '3306')), 'charset': 'utf8mb4',
        'ssl': {'ca': ssl_ca} if ssl_ca else None,
        'local_infile': not readonly, 'autocommit': False,
        'connect_timeout': 5 if readonly else 30,
        'read_timeout': 60 if readonly else 900,
        'write_timeout': 30 if readonly else 900,
    }
