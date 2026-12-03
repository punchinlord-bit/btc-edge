"""Update config.py with Kalshi Partner Account keys."""


def update_config():
    with open('src/btc_edge/config.py', 'r', encoding='utf-8') as f:
        content = f.read()
    
    marker = 'gusto_mode_timeout_seconds: int = Field(default=900, alias="GUSTO_MODE_TIMEOUT_SECONDS")'
    partner_section = '''
    # Kalshi Partner Account (@knowthyself777) configuration
    kalshi_partner_enabled: bool = Field(default=False, alias="KALSHI_PARTNER_ENABLED")
    kalshi_partner_api_key_id: str = Field(default="", alias="KALSHI_PARTNER_API_KEY_ID")
    kalshi_partner_private_key: str = Field(default="", alias="KALSHI_PARTNER_PRIVATE_KEY")
    kalshi_partner_alloc_pct: float = Field(default=0.10, alias="KALSHI_PARTNER_ALLOC_PCT")'''
    
    if marker in content:
        # Find the location and insert partner section after it
        idx = content.find(marker) + len(marker)
        # Insert before the next comment line
        insert_pos = idx
        content = content[:insert_pos] + partner_section + '\n\n    # Lead-lag' + content[idx+55:]
        with open('src/btc_edge/config.py', 'w', encoding='utf-8') as f:
            f.write(content)
        print('Updated config.py successfully')
    else:
        print('Marker not found')
        if 'KALSHI_PARTNER_ENABLED' in content:
            print('Already updated')
        else:
            print('Could not find marker')


if __name__ == '__main__':
    update_config()