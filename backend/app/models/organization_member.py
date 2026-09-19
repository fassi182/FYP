from pydantic import BaseModel, EmailStr


class OrganizationMember(BaseModel):
    organization_id: str
    email: EmailStr
    department: str
    professional_role: str
    status: str = "active"