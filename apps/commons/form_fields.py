"""Form fields for the admin's own pages, reading money and dates as typed here."""
import re

from django import forms
from django.utils import timezone


def guaranies(amount) -> str:
    return f'Gs. {amount:,}'.replace(',', '.')


class GuaraniesField(forms.IntegerField):
    """
    Reads 150.000 as a hundred and fifty thousand, the way it is written here.
    Django's own field drops ".000" as empty decimals and would record Gs. 150.
    """

    widget = forms.TextInput(attrs={'inputmode': 'numeric', 'autocomplete': 'off'})

    def prepare_value(self, value):
        return f'{value:,}'.replace(',', '.') if isinstance(value, int) else value

    def to_python(self, value):
        text = str(value or '').strip()
        if re.fullmatch(r'\d{1,3}([.,\s]\d{3})+', text):
            value = re.sub(r'\D', '', text)
        elif text and not text.isdigit():
            raise forms.ValidationError('Whole guaraníes, like 150.000.')
        return super().to_python(value)


class PastDateField(forms.DateField):
    """A day that already happened, today included."""

    widget = forms.DateInput(attrs={'type': 'date'}, format='%Y-%m-%d')

    def clean(self, value):
        day = super().clean(value)
        if day and day > timezone.localdate():
            raise forms.ValidationError('This date is in the future.')
        return day
