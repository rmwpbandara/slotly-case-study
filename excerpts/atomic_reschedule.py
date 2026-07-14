"""Excerpt from the core API's appointment service (app/services/appointment.py).

Reschedule as a "supersede": the replacement booking is created first — through
the same validated path as any new booking — and the original is retired only
once the replacement is actually valid for the customer. When the salon
requires staff approval, the original stays active as the customer's safety
net until the replacement is approved.

Trimmed for reading: imports and the rest of the module are omitted, so this
file is not runnable standalone.
"""

async def reschedule_appointment(
    tenant_session: AsyncSession,
    appointment_id: int,
    data: AppointmentReschedule,
    rescheduled_by: int,
    business: Optional[Business] = None,
    by_staff: bool = False,
) -> dict[str, Any]:
    """Reschedule an appointment to a new date/time.

    Implemented as "supersede": a brand-new appointment is created for the new
    slot (reusing all of ``create_appointment``'s validation, slot/leave checks,
    totals, timeline and staff-notify), then the original is marked
    ``rescheduled`` and the two rows are linked via
    ``rescheduled_from_id`` / ``rescheduled_to_id``.

    The new appointment inherits the business auto-accept rule through
    ``create_appointment``: ``confirmed`` when auto-accept is on, ``pending``
    (awaiting staff approval) when off. The whole operation runs in the caller's
    transaction, so if creating the new appointment fails validation the original
    is left untouched.

    **The original is retired only once the replacement is actually valid for the
    customer.** With auto-accept ON that is immediately. With auto-accept OFF the
    replacement lands ``pending`` and the original stays ACTIVE as the customer's
    safety net — staff declining the request must not leave them with no booking.
    The original is then retired by ``update_appointment_status`` when the
    replacement is approved (pending → confirmed). Both slots are held meanwhile.

    Args:
        tenant_session: Database session
        appointment_id: Original appointment ID
        data: New date/time (and optional employee/branch override)
        rescheduled_by: User performing the reschedule
        by_staff: True when a staff member is moving the booking from the
            dashboard. Staff are the approvers, so their move confirms
            immediately and supersedes the original even when auto-accept is off.
            Customer/bot reschedules (False) go through the approval queue.

    Returns:
        The new appointment dictionary (carries the resulting status).
    """
    existing = await get_appointment(tenant_session, appointment_id)

    if existing["status"] not in RESCHEDULABLE_STATUSES:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Cannot reschedule an appointment with status '{existing['status']}'",
        )

    # Rebuild the service list from the original booking (keep the same services).
    service_rows = existing.get("services") or []
    if not service_rows:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Original appointment has no services to reschedule",
        )
    new_services = [
        AppointmentServiceCreate(
            service_id=row["service_id"],
            employee_id=data.employee_id if data.employee_id is not None else row.get("employee_id"),
            notes=row.get("notes"),
        )
        for row in service_rows
    ]

    # Carry over the original booking source where it maps to a known value.
    try:
        source = BookingSource(existing.get("booking_source")) if existing.get("booking_source") else BookingSource.WEBSITE
    except ValueError:
        source = BookingSource.WEBSITE

    new_data = AppointmentCreate(
        customer_id=existing["customer_id"],
        branch_id=data.branch_id if data.branch_id is not None else existing["branch_id"],
        employee_id=data.employee_id if data.employee_id is not None else existing.get("employee_id"),
        appointment_date=data.appointment_date,
        start_time=data.start_time,
        services=new_services,
        special_requests=existing.get("special_requests"),
        booking_source=source,
    )

    # Create the replacement booking first; on validation failure this raises and
    # the surrounding transaction rolls back, leaving the original intact.
    new_appointment = await create_appointment(
        tenant_session,
        new_data,
        customer_id=existing["customer_id"],
        created_by=rescheduled_by,
        business=business,
        # Ignore the booking being moved when checking for clashes — it is
        # still active here and only retired (status='rescheduled') below.
        exclude_appointment_id=appointment_id,
        # A staff move needs no approval — staff ARE the approvers.
        force_confirm=by_staff,
    )
    new_id = new_appointment["id"]
    new_date = data.appointment_date.isoformat()
    new_time = data.start_time.strftime("%H:%M")

    # Link the replacement back to the original (both paths).
    prev_count = existing.get("reschedule_count") or 0
    await tenant_session.execute(
        text("""
            UPDATE appointments
            SET rescheduled_from_id = :appointment_id,
                reschedule_count = :reschedule_count
            WHERE id = :new_id
        """),
        {"appointment_id": appointment_id, "new_id": new_id, "reschedule_count": prev_count + 1},
    )

    if new_appointment["status"] == "pending":
        # Approvals are on, so the replacement is only a REQUEST. Keep the
        # original booking active as the customer's safety net: if staff decline
        # the replacement the customer still holds their original slot. The
        # original is retired only when staff approve the replacement
        # (update_appointment_status → _retire_superseded_original). Both slots
        # are held until then.
        await tenant_session.execute(
            text("""
                INSERT INTO appointment_timeline (
                    appointment_id, event_type, event_description,
                    old_value, new_value, user_id
                ) VALUES (
                    :appointment_id, 'rescheduled',
                    :description,
                    JSON_OBJECT('status', :old_status, 'date', :old_date, 'time', :old_time),
                    JSON_OBJECT('status', :old_status, 'requested_appointment_id', :new_id,
                                'date', :new_date, 'time', :new_time),
                    :rescheduled_by
                )
            """),
            {
                "appointment_id": appointment_id,
                "description": (
                    f"Reschedule requested to {new_date} {new_time} "
                    f"(appointment #{new_id}, awaiting approval)"
                ),
                "old_status": existing["status"],
                "old_date": str(existing.get("appointment_date")),
                "old_time": str(existing.get("start_time")),
                "new_id": new_id,
                "new_date": new_date,
                "new_time": new_time,
                "rescheduled_by": rescheduled_by,
            },
        )
    else:
        # Auto-accept on: the move takes effect immediately — retire the original.
        await _retire_superseded_original(
            tenant_session,
            appointment_id,
            new_id,
            actor_id=rescheduled_by,
            new_date=new_date,
            new_time=new_time,
        )

    # Return the fresh state of the new appointment (status reflects auto-accept).
    return await get_appointment(tenant_session, new_id)

