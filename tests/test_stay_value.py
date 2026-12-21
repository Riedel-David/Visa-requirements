from visa_pipeline import stay


def test_is_stay_value():
    assert stay.is_stay_value('Indefinite')
    assert stay.is_stay_value(' unlimited STAY ')
    assert stay.is_stay_value('90 days; ID card valid.')
    assert not stay.is_stay_value('Visa required')
    assert not stay.is_stay_value('Unlimited visa')
    assert not stay.is_stay_value('')


def test_status_phrases_containing_a_duration_are_not_stay_values():
    for text in ('eVisa 90 days', 'Visa required for 30 days', 'Visa not required 30 days',
                 '90 days visa on arrival', '30 days eVisa', '14 days visa free',
                 '90 days; visa on arrival', '30 days; eVisa',
                 '30 days', '3 months', '0 days'):
        assert not stay.is_stay_value(text)
