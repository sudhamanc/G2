"""Galaxy M2M-provisioning custom resource (add-identity-access task 5.3).

Get-or-creates the confidential ``galaxy-dev-m2m`` Cognito client and writes its
``ClientSecret`` straight to Secrets Manager, returning **only the client id** to
CloudFormation (threat model TM-06 / T-17). Standalone: it does not import
``galaxy_common`` (its own :mod:`galaxy_m2m_provisioner.secrets_guard` mirrors
the py-common redaction + ``assert_no_secrets`` behaviour).
"""
