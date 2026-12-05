from django.contrib.admin import AdminSite
from django.contrib.admin.apps import AdminConfig


class VeriMeetAdminSite(AdminSite):
    index_template = 'admin/verimeet_index.html'

    def get_app_list(self, request, app_label=None):
        applications = super().get_app_list(request, app_label)
        for application in applications:
            for entry in application['models']:
                if entry['model']._meta.label == 'accounts.Department':
                    entry['name'] = 'Teams'
        return applications


class VeriMeetAdminConfig(AdminConfig):
    default_site = 'accounts.admin_site.VeriMeetAdminSite'
