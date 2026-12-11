from flask_wtf import FlaskForm
from wtforms import BooleanField, SelectField, StringField, SubmitField, TextAreaField
from wtforms.validators import DataRequired, Email, Optional

from utils.constants import CURRENCIES


class CustomerForm(FlaskForm):
    name = StringField("الاسم", validators=[DataRequired()])
    name_ar = StringField("الاسم بالعربية", validators=[Optional()])
    customer_type = SelectField(
        "النوع",
        choices=[("regular", "عادي"), ("merchant", "تاجر"), ("partner", "شريك")],
        validators=[DataRequired()],
    )
    phone = StringField("الهاتف", validators=[Optional()])
    email = StringField("البريد الإلكتروني", validators=[Optional(), Email()])
    address = TextAreaField("العنوان", validators=[Optional()])
    tax_number = StringField("الرقم الضريبي", validators=[Optional()])
    preferred_currency = SelectField(
        "العملة الافتراضية",
        choices=[(code, data["ar"]) for code, data in CURRENCIES],
        validators=[Optional()],
    )
    is_active = BooleanField("نشط", default=True)
    notes = TextAreaField("ملاحظات", validators=[Optional()])
    submit = SubmitField("حفظ")
