"""Operator report grouping; the retained CP topic taxonomy is unchanged."""
CATEGORIES = (
    'Infrastructure', 'Weather', 'Fire & hazardous incidents', 'Health & medical',
    'Supplies & logistics', 'Security & public safety',
    'Shelter & community support', 'General situation',
)
CATEGORY_TOPICS = {
    'Infrastructure': ('Infrastructure','Power','Water','Comms','Travel/Roads','Fuel'),
    'Weather': ('Weather',),
    'Fire & hazardous incidents': ('Fire',),
    'Health & medical': ('Medical',),
    'Supplies & logistics': ('Fuel','Food','Water','Logistics'),
    'Security & public safety': ('Security',),
    'Shelter & community support': ('Shelter',),
    'General situation': ('General Intel',),
}


def query_topics(categories):
    if not categories:return ()
    if any(c not in CATEGORY_TOPICS for c in categories):raise ValueError('Choose a defined report category.')
    return tuple(sorted({t for c in categories for t in CATEGORY_TOPICS[c]}))


# A protocol sector gets one report home; narrative routing distinguishes
# bottled-water supplies and pipeline service impacts from broad query tags.
SECTOR_HOMES = {
 'overall':('General situation','Overall'), 'overall_status':('General situation','Overall'),
 'power':('Infrastructure','Power'), 'water':('Infrastructure','Water'),
 'communications':('Infrastructure','Communications'), 'comms':('Infrastructure','Communications'),
 'internet':('Infrastructure','Internet'), 'travel':('Infrastructure','Roads'), 'roads':('Infrastructure','Roads'),
 'medical':('Health & medical','Medical'), 'fuel':('Supplies & logistics','Fuel'),
 'food':('Supplies & logistics','Food'), 'resources':('Supplies & logistics','Resources'),
 'crime':('Security & public safety','Crime'), 'civil_unrest':('Security & public safety','Civil unrest'),
 'political':('General situation','Political conditions'), 'shelter':('Shelter & community support','Shelter'),
}
